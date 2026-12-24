"""
myQuant/core/empirical_entry_permission.py

CSV-backed empirical entry permission engine.

Live rules CSV schema is executable and supports optional market-state bounds:
    enabled,priority,rule_id,lot_multiplier,expiry_mode,allow_first_entry,
    entry_atr_slope_min,entry_atr_slope_max,
    entry_ema_gap_signed_min,entry_ema_gap_signed_max,
    momentum_delta_last3_min,momentum_delta_last3_max,
    ema_gap_slope_points_min,ema_gap_slope_points_max,
    green_ticks_min,green_ticks_max,
    seconds_since_last_entry_min,seconds_since_last_entry_max,
    entry_atr_min,entry_atr_max,
    adverse_recent_velocity_min,adverse_recent_velocity_max,
    adverse_points_recent_high_min,adverse_points_recent_high_max,
    adverse_points_session_high_min,adverse_points_session_high_max,
    entry_time_min,entry_time_max

Contract:
- Baseline strategy owns entry permission.
- EntryRules are positive classifications in CLASSIFY_ONLY mode. A missing
  EntryRules match does not block or resize an otherwise valid baseline entry.
- ALLOW_LIST mode is retained only for backward compatibility.
- AvoidRules are an independent rejection overlay. BLOCK may veto any baseline
  candidate, including one with no EntryRules classification.
- EntryRules and AvoidRules do not own sizing in CLASSIFY_ONLY mode. Entry-rule
  lot_multiplier must remain 1.0 and AvoidRules REDUCE_SIZE rows are rejected.
- Min bounds are inclusive; max bounds are exclusive.
- Blank max means no upper bound.
- In ALLOW_LIST mode, first entry uses rows with allow_first_entry=true,
  ignores seconds_since_last_entry, and caps approved lots by
  empirical_entry_permission.first_entry_max_lots.
- In CLASSIFY_ONLY mode, allow_first_entry and spacing affect classification
  only. They never block or resize the baseline entry.
- Later entries use the same classification rows plus spacing when supplied.
- Every raw entry candidate is measured through analyzer-facing EntryRules
  and AvoidRules funnels. Entry candidate logs use [EPE_RULE_FUNNEL]; Avoid
  condition results are embedded as avoid_rule_funnel telemetry. Funnels are
  observational only and never change rule priority, sizing, or permission.
- EPE accepts only canonical runtime feature names: entry_atr_slope,
  entry_ema_gap_signed, momentum_delta_last3, ema_gap_slope_points, green_ticks,
  entry_atr, adverse_recent_velocity,
  adverse_per_minute_last10,
  adverse_points_recent_high, adverse_points_session_high, entry_time,
  ema_gap_over_atr, and atr_pct_premium. No aliases and no fallbacks.
- AvoidRules support price_above_fast_atr=(current_price-ema_fast)/entry_atr
  and fast_slope_atr=ema_fast_slope_points/entry_atr. Nonfinite or nonpositive
  ATR leaves these canonical snapshot features unresolved.
- AvoidRules accept raw ema_gap_delta_last3 from the canonical entry snapshot.
- AvoidRules also support derived atr_relative_delta5 = atr_delta_last5 /
  entry_atr, using the current candidate ATR as denominator. Missing,
  nonfinite, or nonpositive ATR leaves this metric unresolved.
- Blank numeric bounds are wildcards. A populated rule bound requires the
  corresponding canonical runtime feature; missing values never match.
- TP2 recovery state tracker removed. Future-entry recovery sizing is not part
  of empirical entry permission. Any future recovery sizing must be implemented
  as a separate explicit sizing module, not as an overlay hidden inside EPE.
"""

import csv
import json
import logging
import math
import re
from time import perf_counter_ns
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from myQuant.core.apple_observations import APPLE_WARNINGS, measure as measure_apple, observation_metrics
from myQuant.core.events import EntryContext, EntryDecision, WorkingEntryCheck
from myQuant.core.preentry_market_window import (
    ENTRY_QUALITY_FIELDS, ENTRY_QUALITY_VALUE_STATUS, PRICE_PATH_QUALITY_VALUE_STATUS,
)
from myQuant.utils.config_helper import (
    ConfigAccessor,
    resolve_empirical_entry_rules_csv_path,
    resolve_empirical_avoid_rules_csv_path,
)

logger = logging.getLogger(__name__)

AVOID_METRIC_FIELDS = ('atr_delta_last5', 'momentum_quality', 'adverse_per_trade_last5', 'ema_gap_delta_last5', 'ema_fast_slope_points', 'ema_gap_over_atr', 'atr_pct_premium', 'atr_relative_delta5', 'ema_gap_delta_last3', 'price_above_fast_atr', 'fast_slope_atr', 'recent_high_distance_atr', 'bearish_ema_share_180s', 'price_range_position_180s', 'slow_slope_atr', 'entry_atr_to_median_180s', 'signed_drift_fraction_180s', 'signed_drift_fraction_30s', 'previous_parent_both_targets', 'session_high_drawdown', 'rebound_decline_points_180s', 'rebound_unrecovered_fraction_180s') + ENTRY_QUALITY_FIELDS

ENTRY_QUALITY_CONTEXT_FIELDS = tuple(status for _, status in PRICE_PATH_QUALITY_VALUE_STATUS) + ("rebound_180s_status",)
APPLE_QUALITY_RULE_IDS = frozenset({
    "AVOID_RESEARCH_APPLE_QUALITY_A_WEAK_DRIFT",
    "AVOID_RESEARCH_APPLE_QUALITY_B_INEFFICIENT_EXTENSION",
    "AVOID_RESEARCH_APPLE_QUALITY_C_SHALLOW_BOUNCE",
    "AVOID_RESEARCH_APPLE_RESIDUAL_D_STALLED_NEAR_HIGH",
    "AVOID_RESEARCH_APPLE_RESIDUAL_E_WEAK_LATE_BOUNCE",
    "AVOID_RESEARCH_APPLE_RESIDUAL_F_UPPER_RANGE_COMPRESSION",
    "OBSERVE_RESEARCH_APPLE_RESIDUAL_G_LOW_OPPORTUNITY",
    "OBSERVE_RESEARCH_APPLE_RESIDUAL_H_BEARISH_EXPANSION",
})

RULE_ID_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")


def _norm(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text if text else "UNKNOWN"


def _parse_bool(value: Any, *, field_name: str) -> bool:
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    raise ValueError(f"{field_name} must be boolean-like, got {value!r}")


def _parse_float(value: Any, *, field_name: str) -> float:
    if value is None or str(value).strip() == "":
        raise ValueError(f"{field_name} cannot be blank")
    parsed = float(str(value).strip())
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return parsed


def _parse_optional_float(value: Any, *, field_name: str) -> Optional[float]:
    if value is None or str(value).strip() == "":
        return None
    parsed = float(str(value).strip())
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be finite when supplied, got {value!r}")
    return parsed


def _parse_optional_time_seconds(value: Any, *, field_name: str) -> Optional[int]:
    """Parse an optional time-of-day bound into seconds since midnight.

    Accepted forms:
    - blank: wildcard / None
    - HH:MM
    - HH:MM:SS
    - numeric seconds since midnight
    """
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if ":" in text:
        parts = text.split(":")
        if len(parts) not in {2, 3}:
            raise ValueError(f"{field_name} must be HH:MM or HH:MM:SS, got {value!r}")
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            second = int(parts[2]) if len(parts) == 3 else 0
        except ValueError as exc:
            raise ValueError(f"{field_name} must be HH:MM or HH:MM:SS, got {value!r}") from exc
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            raise ValueError(f"{field_name} is outside valid time-of-day range: {value!r}")
        return hour * 3600 + minute * 60 + second

    parsed = float(text)
    if not math.isfinite(parsed) or parsed < 0 or parsed >= 24 * 60 * 60:
        raise ValueError(f"{field_name} numeric value must be seconds since midnight in [0, 86400), got {value!r}")
    if not parsed.is_integer():
        raise ValueError(f"{field_name} numeric value must be whole seconds, got {value!r}")
    return int(parsed)


def _seconds_to_hhmmss(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    total = int(value)
    hour, remainder = divmod(total, 3600)
    minute, second = divmod(remainder, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def _parse_int(value: Any, *, field_name: str) -> int:
    if value is None or str(value).strip() == "":
        raise ValueError(f"{field_name} cannot be blank")
    parsed = int(float(str(value).strip()))
    return parsed


def _parse_optional_int(value: Any, *, field_name: str) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    parsed = float(str(value).strip())
    if not math.isfinite(parsed) or not parsed.is_integer():
        raise ValueError(f"{field_name} must be a whole finite number when supplied, got {value!r}")
    return int(parsed)


def _coerce_required_float(value: Any, *, field_name: str) -> float:
    parsed = _parse_float(value, field_name=field_name)
    return float(parsed)


def _atr_relative_delta5(delta: Optional[float], atr: Optional[float]) -> Optional[float]:
    """Normalize the five-step ATR delta by current ATR, without a fallback."""
    if delta is None or atr is None or not math.isfinite(delta) or not math.isfinite(atr) or atr <= 0:
        return None
    ratio = delta / atr
    return ratio if math.isfinite(ratio) else None


@dataclass(frozen=True)
class EmpiricalEntryFeatures:
    entry_atr_slope: Optional[float]
    entry_ema_gap_signed: Optional[float]
    momentum_delta_last3: Optional[float]
    ema_gap_slope_points: Optional[float]
    green_ticks: Optional[int]
    seconds_since_last_entry: Optional[int]
    entry_atr: Optional[float]
    is_first_entry: bool
    is_expiry_day: bool
    entry_time_seconds: Optional[int] = None
    adverse_recent_velocity: Optional[float] = None
    adverse_per_minute_last10: Optional[float] = None
    adverse_points_session_high: Optional[float] = None
    adverse_points_recent_high: Optional[float] = None
    side: Optional[str] = None
    atr_delta_last5: Optional[float] = None
    momentum_quality: Optional[float] = None
    adverse_per_trade_last5: Optional[float] = None
    ema_gap_delta_last5: Optional[float] = None
    ema_fast_slope_points: Optional[float] = None
    ema_gap_over_atr: Optional[float] = None
    atr_pct_premium: Optional[float] = None
    ema_gap_delta_last3: Optional[float] = None
    price_above_fast_atr: Optional[float] = None
    bearish_ema_share_180s: Optional[float] = None
    price_range_position_180s: Optional[float] = None
    slow_slope_atr: Optional[float] = None
    entry_atr_to_median_180s: Optional[float] = None
    fast_slope_atr: Optional[float] = None
    signed_drift_fraction_180s: Optional[float] = None
    signed_drift_fraction_30s: Optional[float] = None
    previous_parent_both_targets: Optional[float] = None
    rebound_decline_points_180s: Optional[float] = None
    rebound_unrecovered_fraction_180s: Optional[float] = None
    # Freeze the C2.1 value here too. The diagnostic worker may run after another exit.
    adverse_per_position_last5: Optional[float] = None
    signed_drift_fraction_300s: Optional[float] = None
    directional_efficiency_300s: Optional[float] = None
    prior_150s_directional_efficiency: Optional[float] = None
    signed_drift_fraction_300s_status: Optional[str] = None
    directional_efficiency_300s_status: Optional[str] = None
    prior_150s_directional_efficiency_status: Optional[str] = None
    rebound_180s_status: Optional[str] = None
    range_300s_atr: Optional[float] = None
    range_300s_atr_status: Optional[str] = None
    fast_ema_advance_30s_atr: Optional[float] = None
    fast_ema_advance_30s_atr_status: Optional[str] = None
    past150_up2_then_up5_fraction: Optional[float] = None
    past150_up2_then_up5_fraction_status: Optional[str] = None
    last_30s_move_points: Optional[float] = None
    last_30s_status: Optional[str] = None

    @property
    def ema_gap_delta_last5_atr(self) -> Optional[float]:
        delta, atr = self.ema_gap_delta_last5, self.entry_atr
        if (delta is None or atr is None or not math.isfinite(delta)
                or not math.isfinite(atr) or atr <= 0):
            return None
        ratio = delta / atr
        return ratio if math.isfinite(ratio) else None

    @property
    def ema_gap_delta_last5_status(self) -> str:
        if self.entry_atr is None or not math.isfinite(self.entry_atr) or self.entry_atr <= 0:
            return "ATR_UNAVAILABLE"
        return "READY" if self.ema_gap_delta_last5_atr is not None else "EMA_GAP_UNAVAILABLE"

    @property
    def rebound_decline_atr_180s(self) -> Optional[float]:
        decline, atr = self.rebound_decline_points_180s, self.entry_atr
        if (decline is None or atr is None or not math.isfinite(decline)
                or not math.isfinite(atr) or decline < 0 or atr <= 0):
            return None
        ratio = decline / atr
        return ratio if math.isfinite(ratio) else None

    @property
    def rebound_decline_atr_180s_status(self) -> str:
        if self.rebound_decline_atr_180s is not None:
            return "READY"
        if self.rebound_decline_points_180s is None:
            if self.rebound_180s_status and self.rebound_180s_status != "READY":
                return self.rebound_180s_status
            return "REBOUND_UNAVAILABLE"
        if self.entry_atr is None or not math.isfinite(self.entry_atr) or self.entry_atr <= 0:
            return "ATR_UNAVAILABLE"
        return "REBOUND_UNAVAILABLE"

    def entry_quality_telemetry(self) -> Dict[str, Any]:
        """Return the frozen metric values and the history status used at entry."""
        result = {}
        for name, status_name in ENTRY_QUALITY_VALUE_STATUS:
            value = getattr(self, name)
            status = getattr(self, status_name)
            # Legacy callers can still obtain the 30-second observation from
            # the quote window when they did not supply the canonical pair.
            if name == "last_30s_move_points" and value is None and status is None:
                continue
            result[name] = value
            result[status_name] = status or ("READY" if value is not None else "UNAVAILABLE")
        return result

    @property
    def session_high_drawdown(self) -> Optional[float]:
        """Fractional decline from the observed session high at entry."""
        distance, atr, atr_pct = self.adverse_points_session_high, self.entry_atr, self.atr_pct_premium
        if (distance is None or atr is None or atr_pct is None
                or not all(math.isfinite(value) for value in (distance, atr, atr_pct))
                or distance < 0 or atr <= 0 or atr_pct <= 0):
            return None
        price = 100.0 * atr / atr_pct
        high = price + distance
        return distance / high if math.isfinite(high) and high > 0 else None

    @property
    def recent_high_distance_atr(self) -> Optional[float]:
        """Entry-time recent-high distance normalized by positive finite ATR."""
        distance, atr = self.adverse_points_recent_high, self.entry_atr
        if distance is None or atr is None or not math.isfinite(distance) or not math.isfinite(atr) or distance < 0 or atr <= 0:
            return None
        ratio = distance / atr
        return ratio if math.isfinite(ratio) else None

    @property
    def atr_relative_delta5(self) -> Optional[float]:
        return _atr_relative_delta5(self.atr_delta_last5, self.entry_atr)


@dataclass(frozen=True)
class EmpiricalRuleRow:
    enabled: bool
    priority: int
    rule_id: str
    lot_multiplier: float
    expiry_mode: str
    allow_first_entry: bool
    entry_atr_slope_min: Optional[float]
    entry_atr_slope_max: Optional[float]
    entry_ema_gap_signed_min: Optional[float]
    entry_ema_gap_signed_max: Optional[float]
    momentum_delta_last3_min: Optional[float]
    momentum_delta_last3_max: Optional[float]
    ema_gap_slope_points_min: Optional[float]
    ema_gap_slope_points_max: Optional[float]
    green_ticks_min: Optional[int]
    green_ticks_max: Optional[int]
    seconds_since_last_entry_min: Optional[int]
    seconds_since_last_entry_max: Optional[int]
    entry_time_min: Optional[int]
    entry_time_max: Optional[int]
    entry_atr_min: Optional[float]
    entry_atr_max: Optional[float]
    adverse_recent_velocity_min: Optional[float]
    adverse_recent_velocity_max: Optional[float]
    adverse_points_recent_high_min: Optional[float]
    adverse_points_recent_high_max: Optional[float]
    adverse_points_session_high_min: Optional[float]
    adverse_points_session_high_max: Optional[float]


class CsvEmpiricalRuleSet:
    REQUIRED_COLUMNS = {
        "enabled",
        "priority",
        "rule_id",
        "lot_multiplier",
        "expiry_mode",
        "entry_atr_slope_min",
        "entry_atr_slope_max",
        "entry_ema_gap_signed_min",
        "entry_ema_gap_signed_max",
        "seconds_since_last_entry_min",
        "seconds_since_last_entry_max",
    }

    OPTIONAL_COLUMNS = {
        "allow_first_entry",
        "entry_time_min",
        "entry_time_max",
        "entry_atr_min",
        "entry_atr_max",
        "adverse_recent_velocity_min",
        "adverse_recent_velocity_max",
        "adverse_points_recent_high_min",
        "adverse_points_recent_high_max",
        "adverse_points_session_high_min",
        "adverse_points_session_high_max",
        "momentum_delta_last3_min",
        "momentum_delta_last3_max",
        "ema_gap_slope_points_min",
        "ema_gap_slope_points_max",
        "green_ticks_min",
        "green_ticks_max",
    }

    def __init__(
        self,
        *,
        csv_path: str,
        require_unique_priorities: bool,
        fail_on_rule_overlap: bool,
        fail_on_first_entry_overlap: bool,
        first_entry_ignore_time_space: bool,
        require_enabled_rules: bool = True,
    ):
        self.csv_path = self._resolve_path(csv_path)
        self.require_unique_priorities = bool(require_unique_priorities)
        self.fail_on_rule_overlap = bool(fail_on_rule_overlap)
        self.fail_on_first_entry_overlap = bool(fail_on_first_entry_overlap)
        self.first_entry_ignore_time_space = bool(first_entry_ignore_time_space)
        self.require_enabled_rules = bool(require_enabled_rules)
        self.rows = self._load_rows()
        self.active_rows = [row for row in self.rows if row.enabled]
        self._validate_rows()

    @staticmethod
    def _resolve_path(csv_path: str) -> Path:
        return resolve_empirical_entry_rules_csv_path(csv_path)

    def _load_rows(self) -> List[EmpiricalRuleRow]:
        if not self.csv_path.exists():
            raise FileNotFoundError(f"Empirical entry rules CSV not found: {self.csv_path}")

        rows: List[EmpiricalRuleRow] = []
        with self.csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fieldnames = set(reader.fieldnames or [])
            allowed_columns = self.REQUIRED_COLUMNS | self.OPTIONAL_COLUMNS
            missing = sorted(self.REQUIRED_COLUMNS - fieldnames)
            extra = sorted(fieldnames - allowed_columns)
            if missing:
                raise ValueError(f"Empirical entry CSV missing required columns: {missing}")
            if extra:
                raise ValueError(f"Empirical entry CSV has unsupported columns: {extra}")

            for line_no, raw in enumerate(reader, start=2):
                rows.append(
                    EmpiricalRuleRow(
                        enabled=_parse_bool(raw["enabled"], field_name=f"line {line_no}.enabled"),
                        priority=_parse_int(raw["priority"], field_name=f"line {line_no}.priority"),
                        rule_id=str(raw["rule_id"]).strip(),
                        lot_multiplier=_parse_float(raw["lot_multiplier"], field_name=f"line {line_no}.lot_multiplier"),
                        expiry_mode=_norm(raw["expiry_mode"]),
                        allow_first_entry=(
                            True
                            if str(raw.get("allow_first_entry") or "").strip() == ""
                            else _parse_bool(
                                raw.get("allow_first_entry"),
                                field_name=f"line {line_no}.allow_first_entry",
                            )
                        ),
                        entry_atr_slope_min=_parse_optional_float(raw["entry_atr_slope_min"], field_name=f"line {line_no}.entry_atr_slope_min"),
                        entry_atr_slope_max=_parse_optional_float(raw["entry_atr_slope_max"], field_name=f"line {line_no}.entry_atr_slope_max"),
                        entry_ema_gap_signed_min=_parse_optional_float(raw["entry_ema_gap_signed_min"], field_name=f"line {line_no}.entry_ema_gap_signed_min"),
                        entry_ema_gap_signed_max=_parse_optional_float(raw["entry_ema_gap_signed_max"], field_name=f"line {line_no}.entry_ema_gap_signed_max"),
                        momentum_delta_last3_min=_parse_optional_float(raw.get("momentum_delta_last3_min"), field_name=f"line {line_no}.momentum_delta_last3_min"),
                        momentum_delta_last3_max=_parse_optional_float(raw.get("momentum_delta_last3_max"), field_name=f"line {line_no}.momentum_delta_last3_max"),
                        ema_gap_slope_points_min=_parse_optional_float(raw.get("ema_gap_slope_points_min"), field_name=f"line {line_no}.ema_gap_slope_points_min"),
                        ema_gap_slope_points_max=_parse_optional_float(raw.get("ema_gap_slope_points_max"), field_name=f"line {line_no}.ema_gap_slope_points_max"),
                        green_ticks_min=_parse_optional_int(raw.get("green_ticks_min"), field_name=f"line {line_no}.green_ticks_min"),
                        green_ticks_max=_parse_optional_int(raw.get("green_ticks_max"), field_name=f"line {line_no}.green_ticks_max"),
                        seconds_since_last_entry_min=(
                            None if str(raw["seconds_since_last_entry_min"] or "").strip() == ""
                            else _parse_int(raw["seconds_since_last_entry_min"], field_name=f"line {line_no}.seconds_since_last_entry_min")
                        ),
                        seconds_since_last_entry_max=(
                            None if str(raw["seconds_since_last_entry_max"] or "").strip() == ""
                            else _parse_int(raw["seconds_since_last_entry_max"], field_name=f"line {line_no}.seconds_since_last_entry_max")
                        ),
                        entry_time_min=_parse_optional_time_seconds(raw.get("entry_time_min"), field_name=f"line {line_no}.entry_time_min"),
                        entry_time_max=_parse_optional_time_seconds(raw.get("entry_time_max"), field_name=f"line {line_no}.entry_time_max"),
                        entry_atr_min=_parse_optional_float(raw.get("entry_atr_min"), field_name=f"line {line_no}.entry_atr_min"),
                        entry_atr_max=_parse_optional_float(raw.get("entry_atr_max"), field_name=f"line {line_no}.entry_atr_max"),
                        adverse_recent_velocity_min=_parse_optional_float(raw.get("adverse_recent_velocity_min"), field_name=f"line {line_no}.adverse_recent_velocity_min"),
                        adverse_recent_velocity_max=_parse_optional_float(raw.get("adverse_recent_velocity_max"), field_name=f"line {line_no}.adverse_recent_velocity_max"),
                        adverse_points_recent_high_min=_parse_optional_float(raw.get("adverse_points_recent_high_min"), field_name=f"line {line_no}.adverse_points_recent_high_min"),
                        adverse_points_recent_high_max=_parse_optional_float(raw.get("adverse_points_recent_high_max"), field_name=f"line {line_no}.adverse_points_recent_high_max"),
                        adverse_points_session_high_min=_parse_optional_float(raw.get("adverse_points_session_high_min"), field_name=f"line {line_no}.adverse_points_session_high_min"),
                        adverse_points_session_high_max=_parse_optional_float(raw.get("adverse_points_session_high_max"), field_name=f"line {line_no}.adverse_points_session_high_max"),
                    )
                )

        rows.sort(key=lambda row: row.priority)
        return rows

    def _validate_rows(self) -> None:
        if self.require_enabled_rules and not self.active_rows:
            raise ValueError(f"Empirical entry CSV has no enabled rules: {self.csv_path}")

        seen_ids = set()
        seen_priorities = set()
        for row in self.rows:
            if not RULE_ID_PATTERN.fullmatch(row.rule_id):
                raise ValueError(
                    f"Invalid empirical entry rule_id={row.rule_id!r}; "
                    "use uppercase letters, digits, '_' or '-', starting with a letter/digit"
                )
            if row.rule_id in seen_ids:
                raise ValueError(f"Duplicate empirical entry rule_id: {row.rule_id}")
            seen_ids.add(row.rule_id)

            if self.require_unique_priorities and row.priority in seen_priorities:
                raise ValueError(f"Duplicate empirical entry priority: {row.priority}")
            seen_priorities.add(row.priority)

            if row.lot_multiplier <= 0.0 or row.lot_multiplier > 1.0:
                raise ValueError(f"{row.rule_id}: lot_multiplier must be > 0 and <= 1.0")
            if row.expiry_mode not in {"ANY", "EXPIRY", "NON_EXPIRY"}:
                raise ValueError(f"{row.rule_id}: expiry_mode must be ANY, EXPIRY, or NON_EXPIRY")
            self._validate_optional_range(row.rule_id, "entry_atr_slope", row.entry_atr_slope_min, row.entry_atr_slope_max)
            self._validate_optional_range(row.rule_id, "entry_ema_gap_signed", row.entry_ema_gap_signed_min, row.entry_ema_gap_signed_max)
            self._validate_optional_range(row.rule_id, "momentum_delta_last3", row.momentum_delta_last3_min, row.momentum_delta_last3_max)
            self._validate_optional_range(row.rule_id, "ema_gap_slope_points", row.ema_gap_slope_points_min, row.ema_gap_slope_points_max)
            self._validate_optional_range(row.rule_id, "green_ticks", row.green_ticks_min, row.green_ticks_max)
            self._validate_optional_range(row.rule_id, "seconds_since_last_entry", row.seconds_since_last_entry_min, row.seconds_since_last_entry_max)
            self._validate_optional_range(row.rule_id, "entry_time", row.entry_time_min, row.entry_time_max)
            self._validate_optional_range(row.rule_id, "entry_atr", row.entry_atr_min, row.entry_atr_max)
            self._validate_optional_range(row.rule_id, "adverse_recent_velocity", row.adverse_recent_velocity_min, row.adverse_recent_velocity_max)
            self._validate_optional_range(row.rule_id, "adverse_points_recent_high", row.adverse_points_recent_high_min, row.adverse_points_recent_high_max)
            self._validate_optional_range(row.rule_id, "adverse_points_session_high", row.adverse_points_session_high_min, row.adverse_points_session_high_max)

        if self.fail_on_rule_overlap:
            self._validate_no_runtime_overlap(include_time=True)
        if self.fail_on_first_entry_overlap and self.first_entry_ignore_time_space:
            self._validate_no_runtime_overlap(include_time=False)

    @staticmethod
    def _validate_optional_range(
        rule_id: str,
        field_name: str,
        minimum: Optional[float],
        maximum: Optional[float],
    ) -> None:
        if minimum is not None and maximum is not None and maximum <= minimum:
            raise ValueError(
                f"{rule_id}: {field_name}_max must be greater than {field_name}_min"
            )

    def _validate_no_runtime_overlap(self, *, include_time: bool) -> None:
        rows = self.active_rows
        if not include_time:
            # A row explicitly marked later-entry-only cannot match a first entry,
            # so it must not participate in first-entry overlap validation.
            rows = [row for row in rows if row.allow_first_entry]
        for idx, left in enumerate(rows):
            for right in rows[idx + 1:]:
                if not self._rules_overlap(left, right, include_time=include_time):
                    continue

                if not include_time and not self._rules_overlap(
                    left,
                    right,
                    include_time=True,
                ):
                    # The rows are disjoint during normal runtime and overlap only
                    # because first-entry spacing is intentionally ignored. This is
                    # the established csv_live_v1 first-entry contract. Matching is
                    # deterministic because active rows are sorted by unique priority.
                    logger.info(
                        "First-entry spacing-only overlap accepted; priority resolves "
                        "the match: %s(priority=%s) before %s(priority=%s)",
                        left.rule_id,
                        left.priority,
                        right.rule_id,
                        right.priority,
                    )
                    continue

                scope = "full rule" if include_time else "first-entry time-ignored"
                raise ValueError(
                    f"Overlapping empirical entry rules ({scope}): "
                    f"{left.rule_id} and {right.rule_id}"
                )

    @staticmethod
    def _ranges_overlap(
        a_min: Optional[float],
        a_max: Optional[float],
        b_min: Optional[float],
        b_max: Optional[float],
    ) -> bool:
        a_lo = float("-inf") if a_min is None else float(a_min)
        a_hi = float("inf") if a_max is None else float(a_max)
        b_lo = float("-inf") if b_min is None else float(b_min)
        b_hi = float("inf") if b_max is None else float(b_max)
        return a_lo < b_hi and b_lo < a_hi

    @staticmethod
    def _value_in_range(
        value: Optional[float],
        minimum: Optional[float],
        maximum: Optional[float],
    ) -> bool:
        if minimum is None and maximum is None:
            return True
        if value is None:
            return False
        numeric = float(value)
        if minimum is not None and numeric < float(minimum):
            return False
        if maximum is not None and numeric >= float(maximum):
            return False
        return True

    @staticmethod
    def _expiry_overlap(left: EmpiricalRuleRow, right: EmpiricalRuleRow) -> bool:
        return left.expiry_mode == "ANY" or right.expiry_mode == "ANY" or left.expiry_mode == right.expiry_mode

    def _rules_overlap(self, left: EmpiricalRuleRow, right: EmpiricalRuleRow, *, include_time: bool) -> bool:
        if not self._expiry_overlap(left, right):
            return False
        if not self._ranges_overlap(left.entry_atr_slope_min, left.entry_atr_slope_max, right.entry_atr_slope_min, right.entry_atr_slope_max):
            return False
        if not self._ranges_overlap(left.entry_ema_gap_signed_min, left.entry_ema_gap_signed_max, right.entry_ema_gap_signed_min, right.entry_ema_gap_signed_max):
            return False
        if not self._ranges_overlap(left.momentum_delta_last3_min, left.momentum_delta_last3_max, right.momentum_delta_last3_min, right.momentum_delta_last3_max):
            return False
        if not self._ranges_overlap(left.ema_gap_slope_points_min, left.ema_gap_slope_points_max, right.ema_gap_slope_points_min, right.ema_gap_slope_points_max):
            return False
        if not self._ranges_overlap(left.green_ticks_min, left.green_ticks_max, right.green_ticks_min, right.green_ticks_max):
            return False
        if include_time and not self._ranges_overlap(
            left.seconds_since_last_entry_min,
            left.seconds_since_last_entry_max,
            right.seconds_since_last_entry_min,
            right.seconds_since_last_entry_max,
        ):
            return False
        if not self._ranges_overlap(
            left.entry_time_min,
            left.entry_time_max,
            right.entry_time_min,
            right.entry_time_max,
        ):
            return False
        if not self._ranges_overlap(left.entry_atr_min, left.entry_atr_max, right.entry_atr_min, right.entry_atr_max):
            return False
        if not self._ranges_overlap(
            left.adverse_recent_velocity_min,
            left.adverse_recent_velocity_max,
            right.adverse_recent_velocity_min,
            right.adverse_recent_velocity_max,
        ):
            return False
        if not self._ranges_overlap(
            left.adverse_points_recent_high_min,
            left.adverse_points_recent_high_max,
            right.adverse_points_recent_high_min,
            right.adverse_points_recent_high_max,
        ):
            return False
        if not self._ranges_overlap(
            left.adverse_points_session_high_min,
            left.adverse_points_session_high_max,
            right.adverse_points_session_high_min,
            right.adverse_points_session_high_max,
        ):
            return False
        return True

    @staticmethod
    def _expiry_matches(row: EmpiricalRuleRow, is_expiry_day: bool) -> bool:
        if row.expiry_mode == "ANY":
            return True
        if row.expiry_mode == "EXPIRY":
            return is_expiry_day
        if row.expiry_mode == "NON_EXPIRY":
            return not is_expiry_day
        raise ValueError(f"Unsupported expiry_mode: {row.expiry_mode}")

    def has_first_entry_eligible_rules(self) -> bool:
        """Return whether any enabled CSV row may permit the session's first entry."""
        return any(row.allow_first_entry for row in self.active_rows)

    def required_runtime_features(self) -> Tuple[str, ...]:
        """Return optional features required by every active entry rule.

        This supports precise strict validation without globally blocking a
        wildcard rule merely because a different active row uses an optional
        market-state dimension. Row-specific missing features still fail that
        row's match through _value_in_range().
        """
        required_by_all: Optional[set[str]] = None
        for row in self.active_rows:
            row_required = set()
            if row.entry_atr_min is not None or row.entry_atr_max is not None:
                row_required.add("entry_atr")
            if row.momentum_delta_last3_min is not None or row.momentum_delta_last3_max is not None:
                row_required.add("momentum_delta_last3")
            if row.ema_gap_slope_points_min is not None or row.ema_gap_slope_points_max is not None:
                row_required.add("ema_gap_slope_points")
            if row.green_ticks_min is not None or row.green_ticks_max is not None:
                row_required.add("green_ticks")
            if row.adverse_recent_velocity_min is not None or row.adverse_recent_velocity_max is not None:
                row_required.add("adverse_recent_velocity")
            if row.adverse_points_recent_high_min is not None or row.adverse_points_recent_high_max is not None:
                row_required.add("adverse_points_recent_high")
            if row.adverse_points_session_high_min is not None or row.adverse_points_session_high_max is not None:
                row_required.add("adverse_points_session_high")
            required_by_all = (
                row_required
                if required_by_all is None
                else required_by_all & row_required
            )
        return tuple(sorted(required_by_all or set()))

    def readiness_required_runtime_features(self) -> Tuple[str, ...]:
        """Return the union of optional market features used by active rows.

        Entry scanning must not begin until every market-state dimension used
        anywhere in the enabled EntryRules file is numerically available. This
        is deliberately stricter than required_runtime_features(), which is an
        intersection used only for decision-time strict validation.

        Clock time and expiry state are derived from runtime context. Entry
        spacing is excluded because the first-entry contract intentionally
        ignores it and later spacing is derived from the last-entry reference.
        """
        required: set[str] = set()
        for row in self.active_rows:
            if row.entry_atr_min is not None or row.entry_atr_max is not None:
                required.add("entry_atr")
            if row.momentum_delta_last3_min is not None or row.momentum_delta_last3_max is not None:
                required.add("momentum_delta_last3")
            if row.ema_gap_slope_points_min is not None or row.ema_gap_slope_points_max is not None:
                required.add("ema_gap_slope_points")
            if row.green_ticks_min is not None or row.green_ticks_max is not None:
                required.add("green_ticks")
            if row.adverse_recent_velocity_min is not None or row.adverse_recent_velocity_max is not None:
                required.add("adverse_recent_velocity")
            if row.adverse_points_recent_high_min is not None or row.adverse_points_recent_high_max is not None:
                required.add("adverse_points_recent_high")
            if row.adverse_points_session_high_min is not None or row.adverse_points_session_high_max is not None:
                required.add("adverse_points_session_high")
        return tuple(sorted(required))

    FUNNEL_SCHEMA_VERSION = "EPE_RULE_FUNNEL_V1"
    FUNNEL_STAGE_ORDER = (
        "first_entry_eligibility",
        "expiry_mode",
        "entry_atr_slope",
        "entry_ema_gap_signed",
        "momentum_delta_last3",
        "ema_gap_slope_points",
        "green_ticks",
        "seconds_since_last_entry",
        "entry_atr",
        "adverse_recent_velocity",
        "adverse_points_recent_high",
        "adverse_points_session_high",
        "entry_time",
    )

    @staticmethod
    def _range_is_applied(minimum: Optional[float], maximum: Optional[float]) -> bool:
        return minimum is not None or maximum is not None

    def _row_funnel_result(
        self,
        row: EmpiricalRuleRow,
        features: EmpiricalEntryFeatures,
        *,
        detailed: bool = True,
    ) -> Dict[str, Any]:
        """Evaluate one rule without changing matching semantics.

        The funnel order is analytical: ATR slope -> EMA gap -> spacing ->
        optional market refinements -> clock time. Each stage records both the
        standalone condition result and whether the candidate has survived all
        preceding stages. Blank rule bounds are explicit wildcards. First-entry
        spacing is explicitly ignored under the existing EPE contract.
        """
        entry_time_value = (
            None
            if features.entry_time_seconds is None
            else float(features.entry_time_seconds)
        )
        spacing_value = (
            None
            if features.seconds_since_last_entry is None
            else float(features.seconds_since_last_entry)
        )

        stage_specs = (
            (
                "first_entry_eligibility",
                bool(features.is_first_entry),
                bool(row.allow_first_entry) if features.is_first_entry else True,
                "REQUIRED_FOR_FIRST_ENTRY" if features.is_first_entry else "NOT_FIRST_ENTRY",
            ),
            (
                "expiry_mode",
                row.expiry_mode != "ANY",
                self._expiry_matches(row, features.is_expiry_day),
                row.expiry_mode,
            ),
            (
                "entry_atr_slope",
                self._range_is_applied(row.entry_atr_slope_min, row.entry_atr_slope_max),
                self._value_in_range(
                    features.entry_atr_slope,
                    row.entry_atr_slope_min,
                    row.entry_atr_slope_max,
                ),
                "RANGE" if self._range_is_applied(row.entry_atr_slope_min, row.entry_atr_slope_max) else "WILDCARD",
            ),
            (
                "entry_ema_gap_signed",
                self._range_is_applied(row.entry_ema_gap_signed_min, row.entry_ema_gap_signed_max),
                self._value_in_range(
                    features.entry_ema_gap_signed,
                    row.entry_ema_gap_signed_min,
                    row.entry_ema_gap_signed_max,
                ),
                "RANGE" if self._range_is_applied(row.entry_ema_gap_signed_min, row.entry_ema_gap_signed_max) else "WILDCARD",
            ),
            (
                "momentum_delta_last3",
                self._range_is_applied(row.momentum_delta_last3_min, row.momentum_delta_last3_max),
                self._value_in_range(
                    features.momentum_delta_last3,
                    row.momentum_delta_last3_min,
                    row.momentum_delta_last3_max,
                ),
                "RANGE" if self._range_is_applied(row.momentum_delta_last3_min, row.momentum_delta_last3_max) else "WILDCARD",
            ),
            (
                "ema_gap_slope_points",
                self._range_is_applied(row.ema_gap_slope_points_min, row.ema_gap_slope_points_max),
                self._value_in_range(
                    features.ema_gap_slope_points,
                    row.ema_gap_slope_points_min,
                    row.ema_gap_slope_points_max,
                ),
                "RANGE" if self._range_is_applied(row.ema_gap_slope_points_min, row.ema_gap_slope_points_max) else "WILDCARD",
            ),
            (
                "green_ticks",
                self._range_is_applied(row.green_ticks_min, row.green_ticks_max),
                self._value_in_range(
                    features.green_ticks,
                    row.green_ticks_min,
                    row.green_ticks_max,
                ),
                "RANGE" if self._range_is_applied(row.green_ticks_min, row.green_ticks_max) else "WILDCARD",
            ),
            (
                "seconds_since_last_entry",
                (not features.is_first_entry)
                and self._range_is_applied(
                    None if row.seconds_since_last_entry_min is None else float(row.seconds_since_last_entry_min),
                    None if row.seconds_since_last_entry_max is None else float(row.seconds_since_last_entry_max),
                ),
                True
                if features.is_first_entry
                else self._value_in_range(
                    spacing_value,
                    None if row.seconds_since_last_entry_min is None else float(row.seconds_since_last_entry_min),
                    None if row.seconds_since_last_entry_max is None else float(row.seconds_since_last_entry_max),
                ),
                "IGNORED_FIRST_ENTRY"
                if features.is_first_entry
                else (
                    "RANGE"
                    if self._range_is_applied(
                        None if row.seconds_since_last_entry_min is None else float(row.seconds_since_last_entry_min),
                        None if row.seconds_since_last_entry_max is None else float(row.seconds_since_last_entry_max),
                    )
                    else "WILDCARD"
                ),
            ),
            (
                "entry_atr",
                self._range_is_applied(row.entry_atr_min, row.entry_atr_max),
                self._value_in_range(features.entry_atr, row.entry_atr_min, row.entry_atr_max),
                "RANGE" if self._range_is_applied(row.entry_atr_min, row.entry_atr_max) else "WILDCARD",
            ),
            (
                "adverse_recent_velocity",
                self._range_is_applied(row.adverse_recent_velocity_min, row.adverse_recent_velocity_max),
                self._value_in_range(
                    features.adverse_recent_velocity,
                    row.adverse_recent_velocity_min,
                    row.adverse_recent_velocity_max,
                ),
                "RANGE" if self._range_is_applied(row.adverse_recent_velocity_min, row.adverse_recent_velocity_max) else "WILDCARD",
            ),
            (
                "adverse_points_recent_high",
                self._range_is_applied(row.adverse_points_recent_high_min, row.adverse_points_recent_high_max),
                self._value_in_range(
                    features.adverse_points_recent_high,
                    row.adverse_points_recent_high_min,
                    row.adverse_points_recent_high_max,
                ),
                "RANGE" if self._range_is_applied(row.adverse_points_recent_high_min, row.adverse_points_recent_high_max) else "WILDCARD",
            ),
            (
                "adverse_points_session_high",
                self._range_is_applied(row.adverse_points_session_high_min, row.adverse_points_session_high_max),
                self._value_in_range(
                    features.adverse_points_session_high,
                    row.adverse_points_session_high_min,
                    row.adverse_points_session_high_max,
                ),
                "RANGE" if self._range_is_applied(row.adverse_points_session_high_min, row.adverse_points_session_high_max) else "WILDCARD",
            ),
            (
                "entry_time",
                self._range_is_applied(
                    None if row.entry_time_min is None else float(row.entry_time_min),
                    None if row.entry_time_max is None else float(row.entry_time_max),
                ),
                self._value_in_range(
                    entry_time_value,
                    None if row.entry_time_min is None else float(row.entry_time_min),
                    None if row.entry_time_max is None else float(row.entry_time_max),
                ),
                "RANGE"
                if self._range_is_applied(
                    None if row.entry_time_min is None else float(row.entry_time_min),
                    None if row.entry_time_max is None else float(row.entry_time_max),
                )
                else "WILDCARD",
            ),
        )

        if not detailed:
            return {"matched": all(result for _, _, result, _ in stage_specs)}

        cumulative_passed = True
        first_failed_stage: Optional[str] = None
        stages: List[Dict[str, Any]] = []
        for stage_name, applied, condition_passed, mode in stage_specs:
            condition_passed_bool = bool(condition_passed)
            cumulative_passed = cumulative_passed and condition_passed_bool
            if first_failed_stage is None and not condition_passed_bool:
                first_failed_stage = stage_name
            stages.append(
                {
                    "stage": stage_name,
                    "applied": bool(applied),
                    "mode": str(mode),
                    "condition_passed": condition_passed_bool,
                    "cumulative_passed": bool(cumulative_passed),
                }
            )

        return {
            "rule_id": row.rule_id,
            "priority": row.priority,
            "matched": bool(cumulative_passed),
            "first_failed_stage": first_failed_stage,
            "stages": stages,
        }

    def match_with_funnel(
        self,
        features: EmpiricalEntryFeatures,
    ) -> Tuple[Optional[EmpiricalRuleRow], Dict[str, Any]]:
        rule_results: List[Dict[str, Any]] = []
        matched_rows: List[EmpiricalRuleRow] = []

        for row in self.active_rows:
            result = self._row_funnel_result(row, features)
            rule_results.append(result)
            if result["matched"]:
                matched_rows.append(row)

        selected = matched_rows[0] if matched_rows else None
        return selected, {
            "schema_version": self.FUNNEL_SCHEMA_VERSION,
            "stage_order": list(self.FUNNEL_STAGE_ORDER),
            "is_first_entry": bool(features.is_first_entry),
            "seconds_since_last_entry": features.seconds_since_last_entry,
            "active_rule_count": len(self.active_rows),
            "matched_rule_ids": [row.rule_id for row in matched_rows],
            "selected_rule_id": None if selected is None else selected.rule_id,
            "rules": rule_results,
        }

    def match(self, features: EmpiricalEntryFeatures) -> Optional[EmpiricalRuleRow]:
        return next(
            (row for row in self.active_rows
             if self._row_funnel_result(row, features, detailed=False)["matched"]),
            None,
        )


@dataclass(frozen=True)
class AvoidRuleRow:
    enabled: bool
    priority: int
    avoid_rule_id: str
    action: str
    reason: str
    applies_to_entry_rule: str
    side: str
    entry_time_min: Optional[int]
    entry_time_max: Optional[int]
    entry_atr_slope_min: Optional[float]
    entry_atr_slope_max: Optional[float]
    entry_ema_gap_signed_min: Optional[float]
    entry_ema_gap_signed_max: Optional[float]
    seconds_since_last_entry_min: Optional[int]
    seconds_since_last_entry_max: Optional[int]
    entry_atr_min: Optional[float]
    entry_atr_max: Optional[float]
    adverse_recent_velocity_min: Optional[float]
    adverse_recent_velocity_max: Optional[float]
    momentum_delta_last3_min: Optional[float]
    momentum_delta_last3_max: Optional[float]
    green_ticks_min: Optional[int]
    green_ticks_max: Optional[int]
    adverse_per_minute_last10_min: Optional[float]
    adverse_per_minute_last10_max: Optional[float]
    adverse_points_session_high_min: Optional[float]
    adverse_points_session_high_max: Optional[float]
    adverse_points_recent_high_min: Optional[float]
    adverse_points_recent_high_max: Optional[float]
    max_lots_cap: Optional[int]
    size_scalar: Optional[float]
    unresolved_policy: str
    notes: str = ""
    atr_delta_last5_min: Optional[float] = None
    atr_delta_last5_max: Optional[float] = None
    momentum_quality_min: Optional[float] = None
    momentum_quality_max: Optional[float] = None
    adverse_per_trade_last5_min: Optional[float] = None
    adverse_per_trade_last5_max: Optional[float] = None
    ema_gap_delta_last5_min: Optional[float] = None
    ema_gap_delta_last5_max: Optional[float] = None
    price_above_fast_atr_min: Optional[float] = None
    price_above_fast_atr_max: Optional[float] = None
    bearish_ema_share_180s_min: Optional[float] = None
    bearish_ema_share_180s_max: Optional[float] = None
    price_range_position_180s_min: Optional[float] = None
    price_range_position_180s_max: Optional[float] = None
    slow_slope_atr_min: Optional[float] = None
    slow_slope_atr_max: Optional[float] = None
    entry_atr_to_median_180s_min: Optional[float] = None
    entry_atr_to_median_180s_max: Optional[float] = None
    signed_drift_fraction_180s_min: Optional[float] = None
    signed_drift_fraction_180s_max: Optional[float] = None
    signed_drift_fraction_30s_min: Optional[float] = None
    signed_drift_fraction_30s_max: Optional[float] = None
    rebound_decline_points_180s_min: Optional[float] = None
    rebound_decline_points_180s_max: Optional[float] = None
    rebound_unrecovered_fraction_180s_min: Optional[float] = None
    rebound_unrecovered_fraction_180s_max: Optional[float] = None
    previous_parent_both_targets_min: Optional[float] = None
    previous_parent_both_targets_max: Optional[float] = None
    session_high_drawdown_min: Optional[float] = None
    session_high_drawdown_max: Optional[float] = None
    recent_high_distance_atr_min: Optional[float] = None
    recent_high_distance_atr_max: Optional[float] = None
    fast_slope_atr_min: Optional[float] = None
    fast_slope_atr_max: Optional[float] = None
    ema_fast_slope_points_min: Optional[float] = None
    ema_fast_slope_points_max: Optional[float] = None
    ema_gap_over_atr_min: Optional[float] = None
    ema_gap_over_atr_max: Optional[float] = None
    atr_pct_premium_min: Optional[float] = None
    atr_pct_premium_max: Optional[float] = None
    atr_relative_delta5_min: Optional[float] = None
    atr_relative_delta5_max: Optional[float] = None
    ema_gap_delta_last3_min: Optional[float] = None
    ema_gap_delta_last3_max: Optional[float] = None
    signed_drift_fraction_300s_min: Optional[float] = None
    signed_drift_fraction_300s_max: Optional[float] = None
    directional_efficiency_300s_min: Optional[float] = None
    directional_efficiency_300s_max: Optional[float] = None
    prior_150s_directional_efficiency_min: Optional[float] = None
    prior_150s_directional_efficiency_max: Optional[float] = None
    rebound_decline_atr_180s_min: Optional[float] = None
    rebound_decline_atr_180s_max: Optional[float] = None
    range_300s_atr_min: Optional[float] = None
    range_300s_atr_max: Optional[float] = None
    fast_ema_advance_30s_atr_min: Optional[float] = None
    fast_ema_advance_30s_atr_max: Optional[float] = None
    past150_up2_then_up5_fraction_min: Optional[float] = None
    past150_up2_then_up5_fraction_max: Optional[float] = None
    last_30s_move_points_min: Optional[float] = None
    last_30s_move_points_max: Optional[float] = None
    ema_gap_delta_last5_atr_min: Optional[float] = None
    ema_gap_delta_last5_atr_max: Optional[float] = None
    require_missing_exit_history: bool = False


@dataclass(frozen=True)
class AvoidRuleDecision:
    action: str
    matched_rule_ids: Tuple[str, ...]
    matched_reasons: Tuple[str, ...]
    max_lots_cap: Optional[int]
    size_scalar: Optional[float]
    unresolved: Tuple[Tuple[str, str], ...]
    warning_rule_ids: Tuple[str, ...]
    warning_reasons: Tuple[str, ...]
    telemetry: Dict[str, Any]

    @property
    def blocked(self) -> bool:
        return self.action == "BLOCK"

    @property
    def reduced(self) -> bool:
        return self.action == "REDUCE_SIZE"

    @property
    def unresolved_rule_ids(self) -> Tuple[str, ...]:
        """Compatibility view; telemetry emits only the structured form."""
        return tuple(rule_id for rule_id, _field in self.unresolved)


class CsvAvoidRuleSet:
    """
    CSV-backed pre-entry avoid overlay.

    Contract:
    - Rows are ORed; populated columns inside one row are ANDed.
    - Blank numeric bounds are wildcards.
    - Min bounds are inclusive; max bounds are exclusive.
    - require_missing_exit_history scopes a row to an absent adverse_per_trade_last5.
      A recorded zero counts as history. Other conditions still have to pass.
    - BLOCK rows veto any baseline entry candidate in scope, whether or not a
      positive EntryRules classification matched.
    - REDUCE_SIZE is retained only for backward-compatible ALLOW_LIST mode.
      CLASSIFY_ONLY rejects such rows because sizing belongs to ManageRules.
    """

    REQUIRED_COLUMNS = {
        "enabled",
        "priority",
        "avoid_rule_id",
        "action",
        "reason",
        "applies_to_entry_rule",
        "side",
        "entry_atr_slope_min",
        "entry_atr_slope_max",
        "entry_ema_gap_signed_min",
        "entry_ema_gap_signed_max",
        "seconds_since_last_entry_min",
        "seconds_since_last_entry_max",
        "adverse_recent_velocity_min",
        "adverse_recent_velocity_max",
        "adverse_points_session_high_min",
        "adverse_points_session_high_max",
        "adverse_points_recent_high_min",
        "adverse_points_recent_high_max",
        "max_lots_cap",
        "size_scalar",
        "unresolved_policy",
        "notes",
    }

    OPTIONAL_COLUMNS = {
        "entry_time_min",
        "entry_time_max",
        "entry_atr_min",
        "entry_atr_max",
        "momentum_delta_last3_min",
        "momentum_delta_last3_max",
        "green_ticks_min",
        "green_ticks_max",
        "adverse_per_minute_last10_min",
        "adverse_per_minute_last10_max",
        "require_missing_exit_history",
    }

    ACTIONS = {"BLOCK", "REDUCE_SIZE", "WARN_ONLY"}
    UNRESOLVED_POLICIES = {"IGNORE", "WARN_ONLY", "BLOCK"}
    RULE_ID_RE = re.compile(r"^[A-Z0-9_\-]+$")

    OPTIONAL_COLUMNS |= {f"{metric}_{bound}" for metric in AVOID_METRIC_FIELDS for bound in ("min", "max")}

    HISTORY = "AVOID_RESEARCH_1811_APPLE_TIGHT_GAP_HISTORY_SESSION_DISTANCE"
    WEAK = "AVOID_P149L_WEAK_NEARHIGH_ATR"
    UPPER = "AVOID_RESEARCH_1211_APPLE_UPPER_RANGE_EMA_FADE_R115"
    HIGH_ATR = "AVOID_RESEARCH_1811_APPLE_HIGH_ATR_RISE30"

    def __init__(self, *, csv_path: str, study=None, apple_spec=None):
        self.csv_path = self._resolve_path(csv_path)
        self.rows = self._load_rows()
        self._validate_rows()
        # Partition once at startup. A rolling APPLE predicate must never be
        # interpreted as an unconstrained match by the synchronous CSV loop.
        self.apple_spec = apple_spec
        self.active_rows = [row for row in self.rows if row.enabled]
        self.apple_warnings = tuple(row for row in self.active_rows if row.avoid_rule_id in APPLE_WARNINGS)
        for row in self.apple_warnings:
            if ((apple_spec and row.applies_to_entry_rule != apple_spec["apple_target"])
                    or row.action != "WARN_ONLY" or row.unresolved_policy != "IGNORE"
                    or row.side != "*" or row.max_lots_cap is not None or row.size_scalar is not None
                    or any(v is not None for k, v in vars(row).items() if k.endswith(("_min", "_max")))):
                raise ValueError(f"{row.avoid_rule_id}: expected APPLE WARN_ONLY/IGNORE with frozen thresholds")
        self.position_history = study in ("R1", "R3", "R4")
        self.recovery_exception = study in ("R2", "R3", "R4")
        if study is not None:
            required = {self.HISTORY, self.WEAK, self.UPPER, self.HIGH_ATR}
            if required - {r.avoid_rule_id for r in self.active_rows if r.action == "BLOCK"}:
                raise ValueError("C2.1 requires the four reviewed BLOCK rows")
            if study == "R4":  # CE only, validated before freeze. Never edit the CSV.
                self.active_rows = [replace(r, action="WARN_ONLY") if r.avoid_rule_id == self.UPPER else r
                                    for r in self.active_rows]
        self.decision_rows = [row for row in self.active_rows if row.avoid_rule_id not in APPLE_WARNINGS]
        for row in self.decision_rows:
            if row.avoid_rule_id == "AVOID_RESEARCH_P1_FALLING_ATR_GAP":
                target = "ENTRY_P1_EMA015_0225_RH03_13_SH05_15_G6_MOM00_30"
                if (row.action != "BLOCK" or row.applies_to_entry_rule != target
                        or row.entry_atr_slope_min is None or row.atr_relative_delta5_min is None
                        or row.ema_gap_over_atr_min is None):
                    raise ValueError("P1 falling-price requalification row has invalid configuration")

    @staticmethod
    def _resolve_path(csv_path: str) -> Path:
        return resolve_empirical_avoid_rules_csv_path(csv_path)

    @staticmethod
    def _parse_optional_int(value: Any, *, field_name: str) -> Optional[int]:
        if value is None or str(value).strip() == "":
            return None
        return _parse_int(value, field_name=field_name)

    @staticmethod
    def _text_or_star(value: Any) -> str:
        text = str(value or "").strip()
        return text if text else "*"

    def _load_rows(self) -> List[AvoidRuleRow]:
        if not self.csv_path.exists():
            raise FileNotFoundError(f"Empirical avoid rules CSV not found: {self.csv_path}")

        rows: List[AvoidRuleRow] = []
        with self.csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fieldnames = set(reader.fieldnames or [])
            allowed_columns = self.REQUIRED_COLUMNS | self.OPTIONAL_COLUMNS
            missing = sorted(self.REQUIRED_COLUMNS - fieldnames)
            extra = sorted(fieldnames - allowed_columns)
            if missing:
                raise ValueError(f"Empirical avoid CSV missing required columns: {missing}")
            if extra:
                raise ValueError(f"Empirical avoid CSV has unsupported columns: {extra}")

            for line_no, raw in enumerate(reader, start=2):
                rows.append(
                    AvoidRuleRow(
                        enabled=_parse_bool(raw["enabled"], field_name=f"line {line_no}.enabled"),
                        priority=_parse_int(raw["priority"], field_name=f"line {line_no}.priority"),
                        avoid_rule_id=str(raw["avoid_rule_id"]).strip().upper(),
                        action=_norm(raw["action"]),
                        reason=_norm(raw["reason"]),
                        applies_to_entry_rule=str(raw["applies_to_entry_rule"] or "*").strip().upper() or "*",
                        side=str(raw["side"] or "*").strip().upper() or "*",
                        entry_time_min=_parse_optional_time_seconds(raw.get("entry_time_min"), field_name=f"line {line_no}.entry_time_min"),
                        entry_time_max=_parse_optional_time_seconds(raw.get("entry_time_max"), field_name=f"line {line_no}.entry_time_max"),
                        entry_atr_slope_min=_parse_optional_float(raw["entry_atr_slope_min"], field_name=f"line {line_no}.entry_atr_slope_min"),
                        entry_atr_slope_max=_parse_optional_float(raw["entry_atr_slope_max"], field_name=f"line {line_no}.entry_atr_slope_max"),
                        entry_ema_gap_signed_min=_parse_optional_float(raw["entry_ema_gap_signed_min"], field_name=f"line {line_no}.entry_ema_gap_signed_min"),
                        entry_ema_gap_signed_max=_parse_optional_float(raw["entry_ema_gap_signed_max"], field_name=f"line {line_no}.entry_ema_gap_signed_max"),
                        seconds_since_last_entry_min=self._parse_optional_int(raw["seconds_since_last_entry_min"], field_name=f"line {line_no}.seconds_since_last_entry_min"),
                        seconds_since_last_entry_max=self._parse_optional_int(raw["seconds_since_last_entry_max"], field_name=f"line {line_no}.seconds_since_last_entry_max"),
                        entry_atr_min=_parse_optional_float(raw.get("entry_atr_min"), field_name=f"line {line_no}.entry_atr_min"),
                        entry_atr_max=_parse_optional_float(raw.get("entry_atr_max"), field_name=f"line {line_no}.entry_atr_max"),
                        adverse_recent_velocity_min=_parse_optional_float(raw["adverse_recent_velocity_min"], field_name=f"line {line_no}.adverse_recent_velocity_min"),
                        adverse_recent_velocity_max=_parse_optional_float(raw["adverse_recent_velocity_max"], field_name=f"line {line_no}.adverse_recent_velocity_max"),
                        momentum_delta_last3_min=_parse_optional_float(raw.get("momentum_delta_last3_min"), field_name=f"line {line_no}.momentum_delta_last3_min"),
                        momentum_delta_last3_max=_parse_optional_float(raw.get("momentum_delta_last3_max"), field_name=f"line {line_no}.momentum_delta_last3_max"),
                        green_ticks_min=_parse_optional_int(raw.get("green_ticks_min"), field_name=f"line {line_no}.green_ticks_min"),
                        green_ticks_max=_parse_optional_int(raw.get("green_ticks_max"), field_name=f"line {line_no}.green_ticks_max"),
                        adverse_per_minute_last10_min=_parse_optional_float(raw.get("adverse_per_minute_last10_min"), field_name=f"line {line_no}.adverse_per_minute_last10_min"),
                        adverse_per_minute_last10_max=_parse_optional_float(raw.get("adverse_per_minute_last10_max"), field_name=f"line {line_no}.adverse_per_minute_last10_max"),
                        adverse_points_session_high_min=_parse_optional_float(raw["adverse_points_session_high_min"], field_name=f"line {line_no}.adverse_points_session_high_min"),
                        adverse_points_session_high_max=_parse_optional_float(raw["adverse_points_session_high_max"], field_name=f"line {line_no}.adverse_points_session_high_max"),
                        adverse_points_recent_high_min=_parse_optional_float(raw["adverse_points_recent_high_min"], field_name=f"line {line_no}.adverse_points_recent_high_min"),
                        adverse_points_recent_high_max=_parse_optional_float(raw["adverse_points_recent_high_max"], field_name=f"line {line_no}.adverse_points_recent_high_max"),
                        max_lots_cap=self._parse_optional_int(raw["max_lots_cap"], field_name=f"line {line_no}.max_lots_cap"),
                        size_scalar=_parse_optional_float(raw["size_scalar"], field_name=f"line {line_no}.size_scalar"),
                        unresolved_policy=_norm(raw["unresolved_policy"] or "WARN_ONLY"),
                        notes=str(raw["notes"] or "").strip(),
                        atr_delta_last5_min=_parse_optional_float(raw.get("atr_delta_last5_min"), field_name=f"line {line_no}.atr_delta_last5_min"),
                        atr_delta_last5_max=_parse_optional_float(raw.get("atr_delta_last5_max"), field_name=f"line {line_no}.atr_delta_last5_max"),
                        momentum_quality_min=_parse_optional_float(raw.get("momentum_quality_min"), field_name=f"line {line_no}.momentum_quality_min"),
                        momentum_quality_max=_parse_optional_float(raw.get("momentum_quality_max"), field_name=f"line {line_no}.momentum_quality_max"),
                        adverse_per_trade_last5_min=_parse_optional_float(raw.get("adverse_per_trade_last5_min"), field_name=f"line {line_no}.adverse_per_trade_last5_min"),
                        adverse_per_trade_last5_max=_parse_optional_float(raw.get("adverse_per_trade_last5_max"), field_name=f"line {line_no}.adverse_per_trade_last5_max"),
                        ema_gap_delta_last5_min=_parse_optional_float(raw.get("ema_gap_delta_last5_min"), field_name=f"line {line_no}.ema_gap_delta_last5_min"),
                        ema_gap_delta_last5_max=_parse_optional_float(raw.get("ema_gap_delta_last5_max"), field_name=f"line {line_no}.ema_gap_delta_last5_max"),
                        price_above_fast_atr_min=_parse_optional_float(raw.get("price_above_fast_atr_min"), field_name=f"line {line_no}.price_above_fast_atr_min"),
                        price_above_fast_atr_max=_parse_optional_float(raw.get("price_above_fast_atr_max"), field_name=f"line {line_no}.price_above_fast_atr_max"),
                        bearish_ema_share_180s_min=_parse_optional_float(raw.get("bearish_ema_share_180s_min"), field_name=f"line {line_no}.bearish_ema_share_180s_min"),
                        bearish_ema_share_180s_max=_parse_optional_float(raw.get("bearish_ema_share_180s_max"), field_name=f"line {line_no}.bearish_ema_share_180s_max"),
                        price_range_position_180s_min=_parse_optional_float(raw.get("price_range_position_180s_min"), field_name=f"line {line_no}.price_range_position_180s_min"),
                        price_range_position_180s_max=_parse_optional_float(raw.get("price_range_position_180s_max"), field_name=f"line {line_no}.price_range_position_180s_max"),
                        slow_slope_atr_min=_parse_optional_float(raw.get("slow_slope_atr_min"), field_name=f"line {line_no}.slow_slope_atr_min"),
                        slow_slope_atr_max=_parse_optional_float(raw.get("slow_slope_atr_max"), field_name=f"line {line_no}.slow_slope_atr_max"),
                        entry_atr_to_median_180s_min=_parse_optional_float(raw.get("entry_atr_to_median_180s_min"), field_name=f"line {line_no}.entry_atr_to_median_180s_min"),
                        entry_atr_to_median_180s_max=_parse_optional_float(raw.get("entry_atr_to_median_180s_max"), field_name=f"line {line_no}.entry_atr_to_median_180s_max"),
                        signed_drift_fraction_180s_min=_parse_optional_float(raw.get("signed_drift_fraction_180s_min"), field_name=f"line {line_no}.signed_drift_fraction_180s_min"),
                        signed_drift_fraction_180s_max=_parse_optional_float(raw.get("signed_drift_fraction_180s_max"), field_name=f"line {line_no}.signed_drift_fraction_180s_max"),
                        signed_drift_fraction_30s_min=_parse_optional_float(raw.get("signed_drift_fraction_30s_min"), field_name=f"line {line_no}.signed_drift_fraction_30s_min"),
                        signed_drift_fraction_30s_max=_parse_optional_float(raw.get("signed_drift_fraction_30s_max"), field_name=f"line {line_no}.signed_drift_fraction_30s_max"),
                        rebound_decline_points_180s_min=_parse_optional_float(raw.get("rebound_decline_points_180s_min"), field_name=f"line {line_no}.rebound_decline_points_180s_min"),
                        rebound_decline_points_180s_max=_parse_optional_float(raw.get("rebound_decline_points_180s_max"), field_name=f"line {line_no}.rebound_decline_points_180s_max"),
                        rebound_unrecovered_fraction_180s_min=_parse_optional_float(raw.get("rebound_unrecovered_fraction_180s_min"), field_name=f"line {line_no}.rebound_unrecovered_fraction_180s_min"),
                        rebound_unrecovered_fraction_180s_max=_parse_optional_float(raw.get("rebound_unrecovered_fraction_180s_max"), field_name=f"line {line_no}.rebound_unrecovered_fraction_180s_max"),
                        previous_parent_both_targets_min=_parse_optional_float(raw.get("previous_parent_both_targets_min"), field_name=f"line {line_no}.previous_parent_both_targets_min"),
                        previous_parent_both_targets_max=_parse_optional_float(raw.get("previous_parent_both_targets_max"), field_name=f"line {line_no}.previous_parent_both_targets_max"),
                        session_high_drawdown_min=_parse_optional_float(raw.get("session_high_drawdown_min"), field_name=f"line {line_no}.session_high_drawdown_min"),
                        session_high_drawdown_max=_parse_optional_float(raw.get("session_high_drawdown_max"), field_name=f"line {line_no}.session_high_drawdown_max"),
                        recent_high_distance_atr_min=_parse_optional_float(raw.get("recent_high_distance_atr_min"), field_name=f"line {line_no}.recent_high_distance_atr_min"),
                        recent_high_distance_atr_max=_parse_optional_float(raw.get("recent_high_distance_atr_max"), field_name=f"line {line_no}.recent_high_distance_atr_max"),
                        fast_slope_atr_min=_parse_optional_float(raw.get("fast_slope_atr_min"), field_name=f"line {line_no}.fast_slope_atr_min"),
                        fast_slope_atr_max=_parse_optional_float(raw.get("fast_slope_atr_max"), field_name=f"line {line_no}.fast_slope_atr_max"),
                        ema_fast_slope_points_min=_parse_optional_float(raw.get("ema_fast_slope_points_min"), field_name=f"line {line_no}.ema_fast_slope_points_min"),
                        ema_fast_slope_points_max=_parse_optional_float(raw.get("ema_fast_slope_points_max"), field_name=f"line {line_no}.ema_fast_slope_points_max"),
                        ema_gap_over_atr_min=_parse_optional_float(raw.get("ema_gap_over_atr_min"), field_name=f"line {line_no}.ema_gap_over_atr_min"),
                        ema_gap_over_atr_max=_parse_optional_float(raw.get("ema_gap_over_atr_max"), field_name=f"line {line_no}.ema_gap_over_atr_max"),
                        atr_pct_premium_min=_parse_optional_float(raw.get("atr_pct_premium_min"), field_name=f"line {line_no}.atr_pct_premium_min"),
                        atr_pct_premium_max=_parse_optional_float(raw.get("atr_pct_premium_max"), field_name=f"line {line_no}.atr_pct_premium_max"),
                        atr_relative_delta5_min=_parse_optional_float(raw.get("atr_relative_delta5_min"), field_name=f"line {line_no}.atr_relative_delta5_min"),
                        atr_relative_delta5_max=_parse_optional_float(raw.get("atr_relative_delta5_max"), field_name=f"line {line_no}.atr_relative_delta5_max"),
                        ema_gap_delta_last3_min=_parse_optional_float(raw.get("ema_gap_delta_last3_min"), field_name=f"line {line_no}.ema_gap_delta_last3_min"),
                        ema_gap_delta_last3_max=_parse_optional_float(raw.get("ema_gap_delta_last3_max"), field_name=f"line {line_no}.ema_gap_delta_last3_max"),
                        signed_drift_fraction_300s_min=_parse_optional_float(raw.get("signed_drift_fraction_300s_min"), field_name=f"line {line_no}.signed_drift_fraction_300s_min"),
                        signed_drift_fraction_300s_max=_parse_optional_float(raw.get("signed_drift_fraction_300s_max"), field_name=f"line {line_no}.signed_drift_fraction_300s_max"),
                        directional_efficiency_300s_min=_parse_optional_float(raw.get("directional_efficiency_300s_min"), field_name=f"line {line_no}.directional_efficiency_300s_min"),
                        directional_efficiency_300s_max=_parse_optional_float(raw.get("directional_efficiency_300s_max"), field_name=f"line {line_no}.directional_efficiency_300s_max"),
                        prior_150s_directional_efficiency_min=_parse_optional_float(raw.get("prior_150s_directional_efficiency_min"), field_name=f"line {line_no}.prior_150s_directional_efficiency_min"),
                        prior_150s_directional_efficiency_max=_parse_optional_float(raw.get("prior_150s_directional_efficiency_max"), field_name=f"line {line_no}.prior_150s_directional_efficiency_max"),
                        rebound_decline_atr_180s_min=_parse_optional_float(raw.get("rebound_decline_atr_180s_min"), field_name=f"line {line_no}.rebound_decline_atr_180s_min"),
                        rebound_decline_atr_180s_max=_parse_optional_float(raw.get("rebound_decline_atr_180s_max"), field_name=f"line {line_no}.rebound_decline_atr_180s_max"),
                        range_300s_atr_min=_parse_optional_float(raw.get("range_300s_atr_min"), field_name=f"line {line_no}.range_300s_atr_min"),
                        range_300s_atr_max=_parse_optional_float(raw.get("range_300s_atr_max"), field_name=f"line {line_no}.range_300s_atr_max"),
                        fast_ema_advance_30s_atr_min=_parse_optional_float(raw.get("fast_ema_advance_30s_atr_min"), field_name=f"line {line_no}.fast_ema_advance_30s_atr_min"),
                        fast_ema_advance_30s_atr_max=_parse_optional_float(raw.get("fast_ema_advance_30s_atr_max"), field_name=f"line {line_no}.fast_ema_advance_30s_atr_max"),
                        past150_up2_then_up5_fraction_min=_parse_optional_float(raw.get("past150_up2_then_up5_fraction_min"), field_name=f"line {line_no}.past150_up2_then_up5_fraction_min"),
                        past150_up2_then_up5_fraction_max=_parse_optional_float(raw.get("past150_up2_then_up5_fraction_max"), field_name=f"line {line_no}.past150_up2_then_up5_fraction_max"),
                        last_30s_move_points_min=_parse_optional_float(raw.get("last_30s_move_points_min"), field_name=f"line {line_no}.last_30s_move_points_min"),
                        last_30s_move_points_max=_parse_optional_float(raw.get("last_30s_move_points_max"), field_name=f"line {line_no}.last_30s_move_points_max"),
                        ema_gap_delta_last5_atr_min=_parse_optional_float(raw.get("ema_gap_delta_last5_atr_min"), field_name=f"line {line_no}.ema_gap_delta_last5_atr_min"),
                        ema_gap_delta_last5_atr_max=_parse_optional_float(raw.get("ema_gap_delta_last5_atr_max"), field_name=f"line {line_no}.ema_gap_delta_last5_atr_max"),
                        require_missing_exit_history=_parse_bool(
                            str(raw.get("require_missing_exit_history") or "").strip() or "false",
                            field_name=f"line {line_no}.require_missing_exit_history",
                        ),
                    )
                )

        rows.sort(key=lambda row: row.priority)
        return rows

    def _validate_rows(self) -> None:
        seen_ids = set()
        seen_priorities = set()
        for row in self.rows:
            if not self.RULE_ID_RE.fullmatch(row.avoid_rule_id):
                raise ValueError(f"Invalid avoid_rule_id={row.avoid_rule_id!r}; use uppercase letters, digits, '_' or '-'")
            if row.avoid_rule_id in seen_ids:
                raise ValueError(f"Duplicate avoid_rule_id: {row.avoid_rule_id}")
            seen_ids.add(row.avoid_rule_id)
            if row.priority in seen_priorities:
                raise ValueError(f"Duplicate avoid rule priority: {row.priority}")
            seen_priorities.add(row.priority)
            if row.action not in self.ACTIONS:
                raise ValueError(f"{row.avoid_rule_id}: action must be one of {sorted(self.ACTIONS)}")
            if row.unresolved_policy not in self.UNRESOLVED_POLICIES:
                raise ValueError(f"{row.avoid_rule_id}: unresolved_policy must be one of {sorted(self.UNRESOLVED_POLICIES)}")
            if row.require_missing_exit_history and self._range_uses(row, "adverse_per_trade_last5"):
                raise ValueError(
                    f"{row.avoid_rule_id}: require_missing_exit_history cannot be combined "
                    "with adverse_per_trade_last5 bounds"
                )
            if row.applies_to_entry_rule not in {"*", "ANY"} and not RULE_ID_PATTERN.fullmatch(row.applies_to_entry_rule):
                raise ValueError(
                    f"{row.avoid_rule_id}: applies_to_entry_rule must be '*', ANY, "
                    "or a valid entry rule_id using uppercase letters, digits, '_' or '-'"
                )
            if row.side not in {"*", "ANY", "UNKNOWN", "C", "P", "CE", "PE", "CALL", "PUT"}:
                raise ValueError(f"{row.avoid_rule_id}: side must be *, C, P, CE, PE, CALL, or PUT")
            for stem in [
                "entry_time",
                "entry_atr_slope",
                "entry_ema_gap_signed",
                "seconds_since_last_entry",
                "entry_atr",
                "adverse_recent_velocity",
                "momentum_delta_last3",
                "green_ticks",
                "adverse_per_minute_last10",
                "adverse_points_session_high",
                "adverse_points_recent_high",
                *AVOID_METRIC_FIELDS,
            ]:
                lo = getattr(row, f"{stem}_min")
                hi = getattr(row, f"{stem}_max")
                if lo is not None and hi is not None and hi <= lo:
                    raise ValueError(f"{row.avoid_rule_id}: {stem}_max must be greater than {stem}_min")
            if row.action == "REDUCE_SIZE":
                if row.max_lots_cap is None and row.size_scalar is None:
                    raise ValueError(f"{row.avoid_rule_id}: REDUCE_SIZE requires max_lots_cap or size_scalar")
            if row.max_lots_cap is not None and row.max_lots_cap < 0:
                raise ValueError(f"{row.avoid_rule_id}: max_lots_cap must be >= 0")
            if row.size_scalar is not None and not (0.0 <= row.size_scalar <= 1.0):
                raise ValueError(f"{row.avoid_rule_id}: size_scalar must be between 0 and 1")

    @staticmethod
    def _range_uses(row: AvoidRuleRow, stem: str) -> bool:
        return getattr(row, f"{stem}_min") is not None or getattr(row, f"{stem}_max") is not None

    @staticmethod
    def _value_in_optional_range(value: Optional[float], lo: Optional[float], hi: Optional[float]) -> Optional[bool]:
        if lo is None and hi is None:
            return True
        if value is None:
            return None
        val = float(value)
        if lo is not None and val < float(lo):
            return False
        if hi is not None and val >= float(hi):
            return False
        return True

    @staticmethod
    def _int_in_optional_range(value: Optional[int], lo: Optional[int], hi: Optional[int]) -> Optional[bool]:
        if lo is None and hi is None:
            return True
        if value is None:
            return None
        val = int(value)
        if lo is not None and val < int(lo):
            return False
        if hi is not None and val >= int(hi):
            return False
        return True

    @staticmethod
    def _entry_rule_matches(row: AvoidRuleRow, matched_entry_rule_id: str) -> bool:
        target = row.applies_to_entry_rule.upper()
        if target in {"*", "ANY"}:
            return True
        return target == str(matched_entry_rule_id or "").strip().upper()

    @staticmethod
    def _side_matches(row: AvoidRuleRow, side: Optional[str]) -> Optional[bool]:
        target = row.side.upper()
        if target in {"*", "ANY", "UNKNOWN"}:
            return True
        if side is None or not str(side).strip():
            return None
        actual = str(side).strip().upper()
        aliases = {
            "C": {"C", "CE", "CALL"},
            "CE": {"C", "CE", "CALL"},
            "CALL": {"C", "CE", "CALL"},
            "P": {"P", "PE", "PUT"},
            "PE": {"P", "PE", "PUT"},
            "PUT": {"P", "PE", "PUT"},
        }
        return actual in aliases.get(target, {target})

    FUNNEL_SCHEMA_VERSION = "EPE_AVOID_RULE_FUNNEL_V2"
    FUNNEL_STAGE_ORDER = (
        "applies_to_entry_rule",
        "side",
        "entry_time",
        "entry_atr_slope",
        "entry_ema_gap_signed",
        "momentum_delta_last3",
        "green_ticks",
        "seconds_since_last_entry",
        "entry_atr",
        "adverse_recent_velocity",
        "adverse_per_minute_last10",
        "adverse_points_session_high",
        "adverse_points_recent_high",
        "missing_exit_history",
        *AVOID_METRIC_FIELDS,
    )

    def _row_funnel_result(
        self,
        row: AvoidRuleRow,
        features: EmpiricalEntryFeatures,
        matched_entry_rule_id: str,
        *,
        detailed: bool = True,
    ) -> Tuple[bool, bool, str, Dict[str, Any]]:
        """Evaluate one Avoid row and expose every condition result.

        Matching semantics are unchanged: populated fields inside a row are
        ANDed, rows are evaluated in priority order, minimums are inclusive and
        maximums exclusive. A missing populated input is UNRESOLVED and is
        handled later through the row's unresolved_policy.
        """
        # These are the first two conditions. A scope mismatch is a known
        # failure even when later market features are missing.
        if not detailed and (
            not self._entry_rule_matches(row, matched_entry_rule_id)
            or not self._side_matches(row, features.side)
        ):
            return False, False, "", {}

        if self.position_history and row.avoid_rule_id == self.HISTORY:
            features = replace(features, adverse_per_trade_last5=features.adverse_per_position_last5)

        stage_specs = [
            (
                "applies_to_entry_rule",
                row.applies_to_entry_rule not in {"*", "ANY"},
                self._entry_rule_matches(row, matched_entry_rule_id),
                "TARGET" if row.applies_to_entry_rule not in {"*", "ANY"} else "WILDCARD",
            ),
            (
                "side",
                row.side not in {"*", "ANY", "UNKNOWN"},
                self._side_matches(row, features.side),
                "TARGET" if row.side not in {"*", "ANY", "UNKNOWN"} else "WILDCARD",
            ),
            (
                "entry_time",
                self._range_uses(row, "entry_time"),
                self._int_in_optional_range(features.entry_time_seconds, row.entry_time_min, row.entry_time_max),
                "RANGE" if self._range_uses(row, "entry_time") else "WILDCARD",
            ),
            (
                "entry_atr_slope",
                self._range_uses(row, "entry_atr_slope"),
                self._value_in_optional_range(features.entry_atr_slope, row.entry_atr_slope_min, row.entry_atr_slope_max),
                "RANGE" if self._range_uses(row, "entry_atr_slope") else "WILDCARD",
            ),
            (
                "entry_ema_gap_signed",
                self._range_uses(row, "entry_ema_gap_signed"),
                self._value_in_optional_range(features.entry_ema_gap_signed, row.entry_ema_gap_signed_min, row.entry_ema_gap_signed_max),
                "RANGE" if self._range_uses(row, "entry_ema_gap_signed") else "WILDCARD",
            ),
            (
                "momentum_delta_last3",
                self._range_uses(row, "momentum_delta_last3"),
                self._value_in_optional_range(features.momentum_delta_last3, row.momentum_delta_last3_min, row.momentum_delta_last3_max),
                "RANGE" if self._range_uses(row, "momentum_delta_last3") else "WILDCARD",
            ),
            (
                "green_ticks",
                self._range_uses(row, "green_ticks"),
                self._int_in_optional_range(features.green_ticks, row.green_ticks_min, row.green_ticks_max),
                "RANGE" if self._range_uses(row, "green_ticks") else "WILDCARD",
            ),
            (
                "seconds_since_last_entry",
                self._range_uses(row, "seconds_since_last_entry"),
                self._int_in_optional_range(features.seconds_since_last_entry, row.seconds_since_last_entry_min, row.seconds_since_last_entry_max),
                "RANGE" if self._range_uses(row, "seconds_since_last_entry") else "WILDCARD",
            ),
            (
                "entry_atr",
                self._range_uses(row, "entry_atr"),
                self._value_in_optional_range(features.entry_atr, row.entry_atr_min, row.entry_atr_max),
                "RANGE" if self._range_uses(row, "entry_atr") else "WILDCARD",
            ),
            (
                "adverse_recent_velocity",
                self._range_uses(row, "adverse_recent_velocity"),
                self._value_in_optional_range(features.adverse_recent_velocity, row.adverse_recent_velocity_min, row.adverse_recent_velocity_max),
                "RANGE" if self._range_uses(row, "adverse_recent_velocity") else "WILDCARD",
            ),
            (
                "adverse_per_minute_last10",
                self._range_uses(row, "adverse_per_minute_last10"),
                self._value_in_optional_range(features.adverse_per_minute_last10, row.adverse_per_minute_last10_min, row.adverse_per_minute_last10_max),
                "RANGE" if self._range_uses(row, "adverse_per_minute_last10") else "WILDCARD",
            ),
            (
                "adverse_points_session_high",
                self._range_uses(row, "adverse_points_session_high"),
                self._value_in_optional_range(features.adverse_points_session_high, row.adverse_points_session_high_min, row.adverse_points_session_high_max),
                "RANGE" if self._range_uses(row, "adverse_points_session_high") else "WILDCARD",
            ),
            (
                "adverse_points_recent_high",
                self._range_uses(row, "adverse_points_recent_high"),
                self._value_in_optional_range(features.adverse_points_recent_high, row.adverse_points_recent_high_min, row.adverse_points_recent_high_max),
                "RANGE" if self._range_uses(row, "adverse_points_recent_high") else "WILDCARD",
            ),
        ]

        if row.require_missing_exit_history:
            stage_specs.append((
                "missing_exit_history",
                True,
                features.adverse_per_trade_last5 is None,
                "REQUIRED",
            ))

        # Evaluate the same native entry-time metrics used by the research profiles.
        # Missing values remain unresolved; WARN_ONLY rows do not block on missing data.
        for metric in AVOID_METRIC_FIELDS:
            applied = self._range_uses(row, metric)
            stage_specs.append((
                metric, applied,
                self._value_in_optional_range(getattr(features, metric),
                    getattr(row, f"{metric}_min"), getattr(row, f"{metric}_max")),
                "RANGE" if applied else "WILDCARD",
            ))

        if self.recovery_exception and row.avoid_rule_id == self.WEAK:
            # This can remove one veto only. Every other row still participates.
            improving = all(x is not None and math.isfinite(x) and x > 0
                            for x in (features.ema_gap_delta_last5, features.atr_relative_delta5))
            stage_specs.append(("c21_no_joint_recovery", True, not improving, "C2.1"))

        if not detailed:
            for stage_name, _, result, _ in stage_specs:
                if not result:
                    unresolved = result is None
                    return False, unresolved, stage_name if unresolved else "", {}
            return True, False, "", {}

        cumulative_passed = True
        first_failed_stage = ""
        unresolved_field = ""
        stages: List[Dict[str, Any]] = []
        for stage_name, applied, result, mode in stage_specs:
            if result is None:
                condition_status = "UNRESOLVED"
                condition_passed: Optional[bool] = None
                cumulative_passed = False
                if not first_failed_stage:
                    first_failed_stage = stage_name
                    unresolved_field = stage_name
            else:
                condition_passed = bool(result)
                condition_status = "PASS" if condition_passed else "FAIL"
                cumulative_passed = cumulative_passed and condition_passed
                if not condition_passed and not first_failed_stage:
                    first_failed_stage = stage_name

            stages.append(
                {
                    "stage": stage_name,
                    "applied": bool(applied),
                    "mode": str(mode),
                    "condition_status": condition_status,
                    "condition_passed": condition_passed,
                    "cumulative_passed": bool(cumulative_passed),
                }
            )

        unresolved = bool(unresolved_field)
        matched = bool(cumulative_passed and not unresolved)
        funnel = {
            "avoid_rule_id": row.avoid_rule_id,
            "priority": row.priority,
            "action": row.action,
            "unresolved_policy": row.unresolved_policy,
            "matched": matched,
            "unresolved": unresolved,
            "unresolved_field": unresolved_field or None,
            "first_failed_stage": first_failed_stage or None,
            "stages": stages,
        }
        return matched, unresolved, unresolved_field, funnel

    def _row_matches(self, row: AvoidRuleRow, features: EmpiricalEntryFeatures, matched_entry_rule_id: str) -> Tuple[bool, bool, str]:
        """Compatibility wrapper returning (matches, unresolved, field)."""
        matches, unresolved, unresolved_field, _funnel = self._row_funnel_result(
            row,
            features,
            matched_entry_rule_id,
        )
        return matches, unresolved, unresolved_field

    def _build_funnel_telemetry(
        self,
        *,
        matched_entry_rule_id: str,
        rule_results: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return {
            "schema_version": self.FUNNEL_SCHEMA_VERSION,
            "stage_order": list(self.FUNNEL_STAGE_ORDER),
            "matched_entry_rule_id": str(matched_entry_rule_id or ""),
            "active_rule_count": len(self.decision_rows),
            "matched_rule_ids": [
                result["avoid_rule_id"] for result in rule_results if result.get("matched")
            ],
            "rules": rule_results,
        }

    def evaluate(
        self, features: EmpiricalEntryFeatures, *, matched_entry_rule_id: str,
        base_lots: int, detailed: bool = True,
    ) -> AvoidRuleDecision:
        unresolved_items: List[Tuple[str, str]] = []
        warning_rule_ids: List[str] = []
        warning_reasons: List[str] = []

        evaluated_rows: List[Tuple[AvoidRuleRow, bool, bool, str]] = []
        rule_results: List[Dict[str, Any]] = []
        for row in self.decision_rows:
            if row.avoid_rule_id == "AVOID_RESEARCH_P1_FALLING_ATR_GAP":
                # This row has an additional rolling-price and recovery policy.
                continue
            matches, unresolved, unresolved_field, funnel = self._row_funnel_result(
                row,
                features,
                matched_entry_rule_id,
                detailed=detailed,
            )
            evaluated_rows.append((row, matches, unresolved, unresolved_field))
            if detailed:
                rule_results.append(funnel)

        if detailed:
            avoid_rule_funnel = self._build_funnel_telemetry(
                matched_entry_rule_id=matched_entry_rule_id,
                rule_results=rule_results,
            )
        else:
            # The strategy counters need these facts, including matched rows
            # that follow the winning veto in priority order.
            avoid_rule_funnel = {
                "active_rule_count": len(self.decision_rows),
                "matched_rule_ids": [row.avoid_rule_id for row, matched, _, _ in evaluated_rows if matched],
            }

        quality_results = [
            {
                "avoid_rule_id": row.avoid_rule_id,
                "action": row.action,
                "matched": matches,
                "unresolved": unresolved,
                "unresolved_field": unresolved_field or None,
            }
            for row, matches, unresolved, unresolved_field in evaluated_rows
            if row.avoid_rule_id in APPLE_QUALITY_RULE_IDS
            and self._entry_rule_matches(row, matched_entry_rule_id)
            and self._side_matches(row, features.side)
        ]
        if quality_results:
            avoid_rule_funnel["apple_quality_rule_results"] = quality_results

        if not self.decision_rows:
            telemetry = self._telemetry(
                action="NONE",
                matched_rule_ids=[],
                matched_reasons=[],
                unresolved_items=[],
                warning_rule_ids=[],
                warning_reasons=[],
                max_lots_cap=None,
                size_scalar=None,
                avoid_rule_funnel=avoid_rule_funnel,
            )
            return AvoidRuleDecision(
                action="NONE",
                matched_rule_ids=tuple(),
                matched_reasons=tuple(),
                max_lots_cap=None,
                size_scalar=None,
                unresolved=tuple(),
                warning_rule_ids=tuple(),
                warning_reasons=tuple(),
                telemetry=telemetry,
            )

        matched_reduce_ids: List[str] = []
        matched_reduce_reasons: List[str] = []
        cap_candidates: List[int] = []
        scalar_candidates: List[float] = []

        for row, matches, unresolved, unresolved_field in evaluated_rows:
            if unresolved:
                unresolved_items.append((row.avoid_rule_id, unresolved_field))
                if row.unresolved_policy == "BLOCK":
                    reason = f"UNRESOLVED_{unresolved_field}"
                    telemetry = self._telemetry(
                        action="BLOCK",
                        matched_rule_ids=[row.avoid_rule_id],
                        matched_reasons=[reason],
                        unresolved_items=unresolved_items,
                        warning_rule_ids=warning_rule_ids,
                        warning_reasons=warning_reasons,
                        max_lots_cap=None,
                        size_scalar=None,
                        avoid_rule_funnel=avoid_rule_funnel,
                    )
                    return AvoidRuleDecision(
                        "BLOCK",
                        (row.avoid_rule_id,),
                        (reason,),
                        None,
                        None,
                        tuple(unresolved_items),
                        tuple(warning_rule_ids),
                        tuple(warning_reasons),
                        telemetry,
                    )
                if row.unresolved_policy == "WARN_ONLY":
                    warning_rule_ids.append(row.avoid_rule_id)
                    warning_reasons.append(f"UNRESOLVED_{unresolved_field}")
                continue

            if not matches:
                continue

            if row.action == "BLOCK":
                telemetry = self._telemetry(
                    action="BLOCK",
                    matched_rule_ids=[row.avoid_rule_id],
                    matched_reasons=[row.reason],
                    unresolved_items=unresolved_items,
                    warning_rule_ids=warning_rule_ids,
                    warning_reasons=warning_reasons,
                    max_lots_cap=None,
                    size_scalar=None,
                    avoid_rule_funnel=avoid_rule_funnel,
                )
                return AvoidRuleDecision(
                    "BLOCK",
                    (row.avoid_rule_id,),
                    (row.reason,),
                    None,
                    None,
                    tuple(unresolved_items),
                    tuple(warning_rule_ids),
                    tuple(warning_reasons),
                    telemetry,
                )

            if row.action == "REDUCE_SIZE":
                matched_reduce_ids.append(row.avoid_rule_id)
                matched_reduce_reasons.append(row.reason)
                if row.max_lots_cap is not None:
                    cap_candidates.append(int(row.max_lots_cap))
                if row.size_scalar is not None:
                    scalar_candidates.append(float(row.size_scalar))
                continue

            if row.action == "WARN_ONLY":
                warning_rule_ids.append(row.avoid_rule_id)
                warning_reasons.append(row.reason)

        if matched_reduce_ids:
            max_lots_cap = min(cap_candidates) if cap_candidates else None
            size_scalar = min(scalar_candidates) if scalar_candidates else None
            telemetry = self._telemetry(
                action="REDUCE_SIZE",
                matched_rule_ids=matched_reduce_ids,
                matched_reasons=matched_reduce_reasons,
                unresolved_items=unresolved_items,
                warning_rule_ids=warning_rule_ids,
                warning_reasons=warning_reasons,
                max_lots_cap=max_lots_cap,
                size_scalar=size_scalar,
                avoid_rule_funnel=avoid_rule_funnel,
            )
            return AvoidRuleDecision(
                "REDUCE_SIZE",
                tuple(matched_reduce_ids),
                tuple(matched_reduce_reasons),
                max_lots_cap,
                size_scalar,
                tuple(unresolved_items),
                tuple(warning_rule_ids),
                tuple(warning_reasons),
                telemetry,
            )

        telemetry = self._telemetry(
            action="NONE",
            matched_rule_ids=[],
            matched_reasons=[],
            unresolved_items=unresolved_items,
            warning_rule_ids=warning_rule_ids,
            warning_reasons=warning_reasons,
            max_lots_cap=None,
            size_scalar=None,
            avoid_rule_funnel=avoid_rule_funnel,
        )
        return AvoidRuleDecision(
            "NONE",
            tuple(),
            tuple(),
            None,
            None,
            tuple(unresolved_items),
            tuple(warning_rule_ids),
            tuple(warning_reasons),
            telemetry,
        )

    @staticmethod
    def _telemetry(
        *,
        action: str,
        matched_rule_ids: List[str],
        matched_reasons: List[str],
        unresolved_items: List[Tuple[str, str]],
        warning_rule_ids: List[str],
        warning_reasons: List[str],
        max_lots_cap: Optional[int],
        size_scalar: Optional[float],
        avoid_rule_funnel: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "avoid_rules_enabled": True,
            "avoid_action": action,
            "avoid_rule_ids": list(matched_rule_ids),
            "avoid_reasons": list(matched_reasons),
            "avoid_unresolved": [
                {"rule_id": rule_id, "field": field}
                for rule_id, field in unresolved_items
            ],
            "avoid_warning_rule_ids": list(warning_rule_ids),
            "avoid_warning_reasons": list(warning_reasons),
            "avoid_max_lots_cap": max_lots_cap,
            "avoid_size_scalar": size_scalar,
            "avoid_rule_funnel": avoid_rule_funnel,
        }


@dataclass(frozen=True)
class EntryRuleAudit:
    """Exact inputs and the run's rule sets for deferred, observational work."""

    features: EmpiricalEntryFeatures
    entry_rules: CsvEmpiricalRuleSet
    avoid_rules: Optional[CsvAvoidRuleSet]
    matched_entry_rule_id: Optional[str]
    entry_decision_id: Optional[str]
    timestamp: Optional[datetime]
    base_lots: int
    # The writer owns updates to this per-session aggregate. A rollover
    # replaces the engine's reference while already queued records keep theirs.
    summary: Dict[str, Any]

    def avoid_funnel(self) -> Optional[Dict[str, Any]]:
        if self.avoid_rules is None:
            return None
        return self.avoid_rules.evaluate(
            self.features,
            matched_entry_rule_id=self.matched_entry_rule_id or "BASELINE_UNCLASSIFIED",
            base_lots=self.base_lots,
        ).telemetry["avoid_rule_funnel"]


class EmpiricalEntryPermission:
    ENGINE_ID = "csv_live_v1"
    DECISION_SCHEMA_VERSION = "EPE_DECISION_V2"
    ENTRY_RULES_MODES = {"ALLOW_LIST", "CLASSIFY_ONLY"}

    def __init__(self, config: Any):
        self.config = config
        self.config_accessor = ConfigAccessor(config)
        self.cfg = self.config_accessor.get("empirical_entry_permission")

        self.enabled = bool(self.cfg["enabled"])
        self.engine_version = str(self.cfg["engine_version"]).strip()
        if self.engine_version != self.ENGINE_ID:
            raise ValueError(f"Unsupported empirical_entry_permission.engine_version: {self.engine_version}")

        self.strict_feature_validation = bool(self.cfg["strict_feature_validation"])
        self.entry_rules_mode = _norm(
            self.cfg.get("entry_rules_mode", "CLASSIFY_ONLY")
        )
        if self.entry_rules_mode not in self.ENTRY_RULES_MODES:
            raise ValueError(
                "entry_rules_mode must be ALLOW_LIST or CLASSIFY_ONLY"
            )

        self.default_unmatched_action = _norm(self.cfg["default_unmatched_action"])
        if self.default_unmatched_action not in {"BLOCK", "PROBE"}:
            raise ValueError("default_unmatched_action must be BLOCK or PROBE")

        self.first_entry_ignore_time_space = bool(self.cfg["first_entry_ignore_time_space"])
        if not self.first_entry_ignore_time_space:
            raise ValueError("first_entry_ignore_time_space must remain True for csv_live_v1")

        self.first_entry_max_lots = int(self.cfg["first_entry_max_lots"])
        if self.first_entry_max_lots < 1:
            raise ValueError("first_entry_max_lots must be >= 1")

        self.shadow_filters = dict(self.cfg.get("shadow_filters") or {})
        self._validate_shadow_filters()

        self.expiry_day_awareness_enabled = bool(self.cfg["expiry_day_awareness_enabled"])
        self.expiry_day_type = _norm(self.cfg["expiry_day_type"])
        if self.expiry_day_type not in {"NON_EXPIRY", "EXPIRY", "UNKNOWN"}:
            raise ValueError("expiry_day_type must be NON_EXPIRY, EXPIRY, or UNKNOWN")

        self.rule_set: Optional[CsvEmpiricalRuleSet] = None
        if self.enabled:
            self.rule_set = CsvEmpiricalRuleSet(
                csv_path=str(self.cfg["rules_csv_path"]),
                require_unique_priorities=bool(self.cfg["require_unique_priorities"]),
                fail_on_rule_overlap=bool(self.cfg["fail_on_rule_overlap"]),
                fail_on_first_entry_overlap=bool(self.cfg["fail_on_first_entry_overlap"]),
                first_entry_ignore_time_space=self.first_entry_ignore_time_space,
                require_enabled_rules=self.entry_rules_mode == "ALLOW_LIST",
            )

            if self.entry_rules_mode == "CLASSIFY_ONLY":
                non_unit_rows = [
                    row.rule_id
                    for row in self.rule_set.active_rows
                    if not math.isclose(float(row.lot_multiplier), 1.0, rel_tol=0.0, abs_tol=1e-12)
                ]
                if non_unit_rows:
                    raise ValueError(
                        "CLASSIFY_ONLY EntryRules cannot change size; "
                        f"lot_multiplier must be 1.0 for enabled rows: {non_unit_rows}"
                    )

                classification_bound_fields = (
                    "entry_atr_slope_min",
                    "entry_atr_slope_max",
                    "entry_ema_gap_signed_min",
                    "entry_ema_gap_signed_max",
                    "momentum_delta_last3_min",
                    "momentum_delta_last3_max",
                    "ema_gap_slope_points_min",
                    "ema_gap_slope_points_max",
                    "green_ticks_min",
                    "green_ticks_max",
                    "seconds_since_last_entry_min",
                    "seconds_since_last_entry_max",
                    "entry_time_min",
                    "entry_time_max",
                    "entry_atr_min",
                    "entry_atr_max",
                    "adverse_recent_velocity_min",
                    "adverse_recent_velocity_max",
                    "adverse_points_recent_high_min",
                    "adverse_points_recent_high_max",
                    "adverse_points_session_high_min",
                    "adverse_points_session_high_max",
                )
                catch_all_rows = [
                    row.rule_id
                    for row in self.rule_set.active_rows
                    if row.expiry_mode == "ANY"
                    and all(getattr(row, field) is None for field in classification_bound_fields)
                ]
                if catch_all_rows:
                    raise ValueError(
                        "CLASSIFY_ONLY EntryRules must identify a positive subset; "
                        f"catch-all rows are not allowed: {catch_all_rows}"
                    )

        study = config.get("gate_c21") if hasattr(config, "get") else None
        if study is not None and config.get("run_profile") != "FILE_PAPER":
            raise ValueError("C2.1 is restricted to FILE_PAPER")
        self.c21_history = [] if study in ("R1", "R3", "R4") else None
        self.avoid_rules_enabled = bool(self.cfg.get("avoid_rules_enabled", False))
        self.file_policy = config.get("file_policy")
        if self.file_policy and config.get("run_profile") != "FILE_PAPER":
            raise ValueError("PARENT protection requires FILE_PAPER")
        self.file_apple_protection = config.get("file_apple_protection", False)
        if self.file_apple_protection and (
            self.file_apple_protection is not True or config.get("run_profile") != "FILE_PAPER"
            or not self.enabled or not self.avoid_rules_enabled
        ):
            raise ValueError("APPLE protection requires FILE_PAPER with EntryRules and AvoidRules enabled")
        self.avoid_rule_set: Optional[CsvAvoidRuleSet] = None
        if self.enabled and self.avoid_rules_enabled:
            avoid_csv_path = str(self.cfg.get("avoid_rules_csv_path", "")).strip()
            if not avoid_csv_path:
                raise ValueError("empirical_entry_permission.avoid_rules_csv_path cannot be blank when avoid_rules_enabled=True")
            self.avoid_rule_set = CsvAvoidRuleSet(
                csv_path=avoid_csv_path, study=study, apple_spec=self.cfg.get("apple_observation"),
            )
            if self.avoid_rule_set.apple_warnings and not self.avoid_rule_set.apple_spec:
                raise ValueError("Enabled APPLE warnings need frozen apple_observation settings")
            if self.file_apple_protection and len(self.avoid_rule_set.apple_warnings) != len(APPLE_WARNINGS):
                raise ValueError("APPLE protection requires both 1D and 2C observation rows enabled")
            enabled_entry_rule_ids = {
                row.rule_id
                for row in (
                    self.rule_set.active_rows
                    if self.rule_set is not None
                    else []
                )
            }
            permitted_non_entry_targets = {
                "*",
                "ANY",
                "BASELINE_UNCLASSIFIED",
            }
            incompatible_targets = [
                {
                    "avoid_rule_id": row.avoid_rule_id,
                    "applies_to_entry_rule": row.applies_to_entry_rule,
                }
                for row in self.avoid_rule_set.active_rows
                if row.applies_to_entry_rule
                not in permitted_non_entry_targets
                and row.applies_to_entry_rule not in enabled_entry_rule_ids
            ]
            if incompatible_targets:
                raise ValueError(
                    "Enabled AvoidRules reference EntryRule IDs that are not "
                    "enabled in EntryRules.csv: "
                    f"{incompatible_targets}"
                )
            if self.entry_rules_mode == "CLASSIFY_ONLY":
                reduce_rows = [
                    row.avoid_rule_id
                    for row in self.avoid_rule_set.active_rows
                    if row.action == "REDUCE_SIZE"
                ]
                if reduce_rows:
                    raise ValueError(
                        "CLASSIFY_ONLY reserves sizing for future ManageRules; "
                        f"AvoidRules REDUCE_SIZE rows are not allowed: {reduce_rows}"
                    )

        self.market_features: Dict[str, Any] = {
            **dict.fromkeys((*ENTRY_QUALITY_FIELDS, *ENTRY_QUALITY_CONTEXT_FIELDS)),
            "atr_delta_last5": None,
            "atr_relative_delta5": None,
            "momentum_quality": None,
            "adverse_per_trade_last5": None,
            "ema_gap_delta_last5": None,
            "ema_gap_delta_last3": None,
            "ema_fast_slope_points": None,

            "entry_atr_slope": None,
            "entry_ema_gap_signed": None,
            "momentum_delta_last3": None,
            "ema_gap_slope_points": None,
            "green_ticks": None,
            "entry_atr": None,
            "adverse_recent_velocity": None,
            "adverse_per_minute_last10": None,
            "adverse_points_session_high": None,
            "adverse_points_recent_high": None,
            "side": None,
        }
        self._market_features_updated = False
        self.last_context: Optional[EntryContext] = None
        self.last_decision: Optional[EntryDecision] = None
        self.last_entry_time: Optional[datetime] = None
        self.last_entry_price: Optional[float] = None
        self._reset_rule_match_funnel()

    def _validate_shadow_filters(self) -> None:
        """Validate non-blocking research filters without loading them as rules."""
        supported = {"momentum_lt_minus_10"}
        unknown = sorted(set(self.shadow_filters) - supported)
        if unknown:
            raise ValueError(f"Unsupported empirical shadow filter(s): {unknown}")

        for filter_id, raw_spec in self.shadow_filters.items():
            if not isinstance(raw_spec, Mapping):
                raise ValueError(f"Shadow filter {filter_id} must be a mapping")
            if not bool(raw_spec.get("enabled", False)):
                continue
            if filter_id != "momentum_lt_minus_10":
                continue
            if str(raw_spec.get("feature", "")).strip() != "momentum_delta_last3":
                raise ValueError(
                    "Shadow filter momentum_lt_minus_10 must use "
                    "feature=momentum_delta_last3"
                )
            if _norm(raw_spec.get("operator", "")) != "LT":
                raise ValueError(
                    "Shadow filter momentum_lt_minus_10 must use operator=LT"
                )
            threshold = _parse_float(
                raw_spec.get("threshold"),
                field_name="shadow_filters.momentum_lt_minus_10.threshold",
            )
            if not math.isclose(threshold, -10.0, rel_tol=0.0, abs_tol=1e-12):
                raise ValueError(
                    "Shadow filter momentum_lt_minus_10 threshold must be -10.0"
                )

    def _shadow_filter_telemetry(
        self,
        features: EmpiricalEntryFeatures,
    ) -> Dict[str, Any]:
        """Return explicit, non-blocking shadow-filter observations."""
        spec = self.shadow_filters.get("momentum_lt_minus_10") or {}
        enabled = bool(spec.get("enabled", False))
        threshold = float(spec.get("threshold", -10.0))
        value = features.momentum_delta_last3

        if not enabled:
            status = "DISABLED"
            matched = None
        elif value is None:
            status = "UNRESOLVED"
            matched = None
        else:
            matched = bool(float(value) < threshold)
            status = "MATCH" if matched else "NO_MATCH"

        observation = {
            "enabled": enabled,
            "feature": "momentum_delta_last3",
            "operator": "LT",
            "threshold": threshold,
            "value": value,
            "matched": matched,
            "status": status,
            "effect": "OBSERVE_ONLY",
            "blocking": False,
        }
        return {
            "shadow_filters_enabled": enabled,
            "shadow_filter_execution_effect": "OBSERVE_ONLY",
            "shadow_filters": {
                "MOMENTUM_LT_MINUS10": observation,
            },
            # Flat fields make workbook/log analysis straightforward while the
            # nested record remains extensible for future shadow candidates.
            "shadow_momentum_lt_minus_10": matched,
            "shadow_momentum_lt_minus_10_value": value,
            "shadow_momentum_lt_minus_10_threshold": threshold,
            "shadow_momentum_lt_minus_10_status": status,
        }

    @staticmethod
    def _new_funnel_rule_counter(stage_order: Tuple[str, ...]) -> Dict[str, Any]:
        return {
            "cumulative_pass_counts": {stage: 0 for stage in stage_order},
            "condition_pass_counts": {stage: 0 for stage in stage_order},
            "applied_counts": {stage: 0 for stage in stage_order},
            "first_fail_counts": {stage: 0 for stage in stage_order},
            "matched_count": 0,
            "selected_count": 0,
        }

    def _new_funnel_segment(self) -> Dict[str, Any]:
        stage_order = (
            tuple(self.rule_set.FUNNEL_STAGE_ORDER)
            if self.rule_set is not None
            else tuple()
        )
        rules = {
            row.rule_id: self._new_funnel_rule_counter(stage_order)
            for row in (self.rule_set.active_rows if self.rule_set is not None else [])
        }
        return {
            "candidate_count": 0,
            "any_rule_match_count": 0,
            "no_rule_match_count": 0,
            "rules": rules,
        }

    def _reset_rule_match_funnel(self) -> None:
        self._rule_match_funnel: Dict[str, Any] = {
            "schema_version": CsvEmpiricalRuleSet.FUNNEL_SCHEMA_VERSION,
            "stage_order": list(CsvEmpiricalRuleSet.FUNNEL_STAGE_ORDER),
            "segments": {
                "ALL": self._new_funnel_segment(),
                "FIRST": self._new_funnel_segment(),
                "LATER": self._new_funnel_segment(),
            },
        }

    def _record_rule_match_funnel(
        self,
        funnel: Dict[str, Any],
        *,
        entry_decision_id: Optional[str],
    ) -> None:
        if not self.enabled or self.rule_set is None:
            return

        timestamp = self.last_context.timestamp if self.last_context is not None else None
        payload = self.record_rule_funnel(self._rule_match_funnel, funnel, entry_decision_id, timestamp)
        logger.info("[EPE_RULE_FUNNEL] %s", json.dumps(payload, separators=(",", ":"), sort_keys=True))

    @staticmethod
    def record_rule_funnel(summary, funnel, entry_decision_id, timestamp):
        """Accumulate per-rule evidence and return the compact analyzer record."""
        segment_names = ["ALL", "FIRST" if funnel.get("is_first_entry") else "LATER"]
        selected_rule_id = funnel.get("selected_rule_id")
        has_match = bool(funnel.get("matched_rule_ids"))

        for segment_name in segment_names:
            segment = summary["segments"][segment_name]
            segment["candidate_count"] += 1
            if has_match:
                segment["any_rule_match_count"] += 1
            else:
                segment["no_rule_match_count"] += 1

            for rule_result in funnel.get("rules", []):
                rule_id = str(rule_result.get("rule_id"))
                rule_counter = segment["rules"].get(rule_id)
                if rule_counter is None:
                    continue
                for stage in rule_result.get("stages", []):
                    stage_name = str(stage.get("stage"))
                    if stage.get("applied"):
                        rule_counter["applied_counts"][stage_name] += 1
                    if stage.get("condition_passed"):
                        rule_counter["condition_pass_counts"][stage_name] += 1
                    if stage.get("cumulative_passed"):
                        rule_counter["cumulative_pass_counts"][stage_name] += 1
                first_failed_stage = rule_result.get("first_failed_stage")
                if first_failed_stage is not None:
                    rule_counter["first_fail_counts"][str(first_failed_stage)] += 1
                if rule_result.get("matched"):
                    rule_counter["matched_count"] += 1
                if selected_rule_id == rule_id:
                    rule_counter["selected_count"] += 1

        compact_rules = [
            {
                "rule_id": result.get("rule_id"),
                "priority": result.get("priority"),
                "matched": result.get("matched"),
                "first_failed_stage": result.get("first_failed_stage"),
            }
            for result in funnel.get("rules", [])
        ]
        return {
            "schema_version": CsvEmpiricalRuleSet.FUNNEL_SCHEMA_VERSION,
            "entry_decision_id": entry_decision_id,
            "timestamp": timestamp.isoformat() if isinstance(timestamp, datetime) else None,
            "is_first_entry": funnel.get("is_first_entry"),
            "seconds_since_last_entry": funnel.get("seconds_since_last_entry"),
            "matched_rule_ids": funnel.get("matched_rule_ids", []),
            "selected_rule_id": selected_rule_id,
            "rules": compact_rules,
        }

    def get_rule_match_funnel_summary(self) -> Dict[str, Any]:
        """Return an analyzer-friendly copy of the current session funnel."""
        return json.loads(json.dumps(self._rule_match_funnel))

    def record_completed_position(self, position_id, exit_time, trades):
        """C2.1 only. The single position owns the contiguous tail of paper sales."""
        history = self.c21_history
        if history is None or (history and history[-1][0] == position_id):
            return
        gross, quantity = Decimal(0), 0
        for sale in reversed(trades):
            if sale.position_id != position_id:
                break
            gross += (Decimal(str(sale.exit_price)) - Decimal(str(sale.entry_price))) * sale.quantity
            quantity += sale.quantity
        if not quantity:
            raise ValueError("No completed paper sales for C2.1 history")
        history.append((position_id, exit_time.date(), max(Decimal(0), -gross / quantity)))

    def _position_adverse(self, at):
        if not self.c21_history or at is None:
            return None
        losses = [loss for _, day, loss in self.c21_history[-5:] if day == at.date()]
        return float(sum(losses) / len(losses)) if losses else None

    def on_session_start(self) -> None:
        if self.c21_history is not None:
            self.c21_history.clear()
        self.p1_requalification_armed = False
        self.p1_signed_drift_fraction = None
        self.clear_last_entry_reference()
        self.last_context = None
        self.market_features["entry_atr_slope"] = None
        self.market_features["entry_ema_gap_signed"] = None
        self.market_features["momentum_delta_last3"] = None
        self.market_features["ema_gap_slope_points"] = None
        self.market_features["green_ticks"] = None
        self.market_features["entry_atr"] = None
        self.market_features["adverse_recent_velocity"] = None
        self.market_features["adverse_per_minute_last10"] = None
        self.market_features["adverse_points_session_high"] = None
        self.market_features["adverse_points_recent_high"] = None
        self.market_features["side"] = None
        for metric in (*AVOID_METRIC_FIELDS, *ENTRY_QUALITY_CONTEXT_FIELDS):
            self.market_features[metric] = None
        self._market_features_updated = False
        self._reset_rule_match_funnel()

    def on_session_end(self) -> None:
        if not self.defer_rule_audit:
            self.log_rule_funnel_summary()
        self.clear_last_entry_reference()

    def log_rule_funnel_summary(self) -> None:
        if self.enabled and self.rule_set is not None:
            logger.warning(
                "[EPE_RULE_FUNNEL_SUMMARY] %s",
                json.dumps(
                    self.get_rule_match_funnel_summary(),
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )

    def on_exit(self, **kwargs: Any) -> None:
        return None

    def update_runtime_context(self, context: EntryContext) -> None:
        self.last_context = context

    def readiness_required_market_features(self) -> Tuple[str, ...]:
        """Return canonical market metrics that must be ready before scanning.

        ATR slope and signed EMA gap are mandatory for every EPE decision.

        In ALLOW_LIST mode, optional EntryRules dimensions may gate scanning
        because those rules own permission. In CLASSIFY_ONLY mode, optional
        classification dimensions must never pause baseline scanning; a row
        simply does not classify until its own inputs are available. AvoidRules
        handle missing optional inputs through their row-level unresolved_policy.
        """
        required = {"entry_atr_slope", "entry_ema_gap_signed"}
        if self.entry_rules_mode == "ALLOW_LIST" and self.rule_set is not None:
            required.update(self.rule_set.readiness_required_runtime_features())
        return tuple(sorted(required))

    def refresh_market_state(self, context: EntryContext) -> Dict[str, Any]:
        self.update_runtime_context(context)
        return {
            "engine": self.ENGINE_ID,
            "enabled": self.enabled,
            "changed": False,
            "state_before": "CSV_READY" if self.enabled else "DISABLED",
            "state_after": "CSV_READY" if self.enabled else "DISABLED",
            "reason": "CSV_EMPIRICAL_ENTRY_CONTEXT_REFRESH",
        }

    def clear_market_features(self) -> None:
        """Clear the current candidate feature snapshot.

        This is used when the canonical source is unavailable for the current
        candidate. It prevents stale prior-candidate values from being emitted.
        Missing values remain explicit; no defaults or fallbacks are applied.
        """
        for key in (
            "entry_atr_slope",
            "entry_ema_gap_signed",
            "momentum_delta_last3",
            "ema_gap_slope_points",
            "green_ticks",
            "entry_atr",
            "adverse_recent_velocity",
            "adverse_per_minute_last10",
            "adverse_points_session_high",
            "adverse_points_recent_high",
            *AVOID_METRIC_FIELDS,
            *ENTRY_QUALITY_CONTEXT_FIELDS,
        ):
            self.market_features[key] = None
        self.market_features["side"] = None
        self._market_features_updated = False

    def update_market_features(
        self,
        *,
        entry_atr_slope: Any,
        entry_ema_gap_signed: Any,
        momentum_delta_last3: Any = None,
        ema_gap_slope_points: Any = None,
        green_ticks: Any = None,
        entry_atr: Any = None,
        adverse_recent_velocity: Any = None,
        adverse_per_minute_last10: Any = None,
        adverse_points_session_high: Any = None,
        adverse_points_recent_high: Any = None,
        atr_delta_last5: Any = None,
        momentum_quality: Any = None,
        adverse_per_trade_last5: Any = None,
        ema_gap_delta_last5: Any = None,
        ema_gap_delta_last3: Any = None,
        ema_fast_slope_points: Any = None,
        ema_gap_over_atr: Any = None,
        atr_pct_premium: Any = None,
        price_above_fast_atr: Any = None,
        bearish_ema_share_180s: Any = None,
        price_range_position_180s: Any = None,
        slow_slope_atr: Any = None,
        entry_atr_to_median_180s: Any = None,
        fast_slope_atr: Any = None,
        signed_drift_fraction_180s: Any = None,
        signed_drift_fraction_30s: Any = None,
        rebound_decline_points_180s: Any = None,
        rebound_unrecovered_fraction_180s: Any = None,
        signed_drift_fraction_300s: Any = None,
        directional_efficiency_300s: Any = None,
        prior_150s_directional_efficiency: Any = None,
        signed_drift_fraction_300s_status: Optional[str] = None,
        directional_efficiency_300s_status: Optional[str] = None,
        prior_150s_directional_efficiency_status: Optional[str] = None,
        rebound_180s_status: Optional[str] = None,
        range_300s_atr: Any = None,
        range_300s_atr_status: Optional[str] = None,
        fast_ema_advance_30s_atr: Any = None,
        fast_ema_advance_30s_atr_status: Optional[str] = None,
        past150_up2_then_up5_fraction: Any = None,
        past150_up2_then_up5_fraction_status: Optional[str] = None,
        last_30s_move_points: Any = None,
        last_30s_status: Optional[str] = None,
        previous_parent_both_targets: Any = None,
        side: Any = None,
    ) -> None:
        # Atomic update contract:
        # - never leave a half-updated feature set
        # - never allow stale prior-tick features after a failed parse
        self._market_features_updated = False
        for key in (
            "entry_atr_slope",
            "entry_ema_gap_signed",
            "momentum_delta_last3",
            "ema_gap_slope_points",
            "green_ticks",
            "entry_atr",
            "adverse_recent_velocity",
            "adverse_per_minute_last10",
            "adverse_points_session_high",
            "adverse_points_recent_high",
            *AVOID_METRIC_FIELDS,
            *ENTRY_QUALITY_CONTEXT_FIELDS,
        ):
            self.market_features[key] = None
        self.market_features["side"] = None

        parsed_atr_slope = _coerce_required_float(
            entry_atr_slope,
            field_name="entry_atr_slope",
        )
        parsed_ema_gap_signed = _coerce_required_float(
            entry_ema_gap_signed,
            field_name="entry_ema_gap_signed",
        )
        parsed_momentum_delta_last3 = _parse_optional_float(
            momentum_delta_last3,
            field_name="momentum_delta_last3",
        )
        parsed_ema_gap_slope_points = _parse_optional_float(
            ema_gap_slope_points,
            field_name="ema_gap_slope_points",
        )
        parsed_green_ticks = _parse_optional_int(
            green_ticks,
            field_name="green_ticks",
        )
        parsed_entry_atr = _parse_optional_float(
            entry_atr,
            field_name="entry_atr",
        )
        parsed_adverse_recent_velocity = _parse_optional_float(
            adverse_recent_velocity,
            field_name="adverse_recent_velocity",
        )
        parsed_adverse_per_minute_last10 = _parse_optional_float(
            adverse_per_minute_last10,
            field_name="adverse_per_minute_last10",
        )
        parsed_adverse_points_session_high = _parse_optional_float(
            adverse_points_session_high,
            field_name="adverse_points_session_high",
        )
        parsed_adverse_points_recent_high = _parse_optional_float(
            adverse_points_recent_high,
            field_name="adverse_points_recent_high",
        )

        parsed_avoid_metrics = {
            name: _parse_optional_float(value, field_name=name)
            for name, value in {
                "atr_delta_last5": atr_delta_last5,
                "momentum_quality": momentum_quality,
                "adverse_per_trade_last5": adverse_per_trade_last5,
                "ema_gap_delta_last5": ema_gap_delta_last5,
                "ema_gap_delta_last3": ema_gap_delta_last3,
                "ema_fast_slope_points": ema_fast_slope_points,
                "ema_gap_over_atr": ema_gap_over_atr,
                "atr_pct_premium": atr_pct_premium,
                "price_above_fast_atr": price_above_fast_atr,
                "bearish_ema_share_180s": bearish_ema_share_180s,
                "price_range_position_180s": price_range_position_180s,
                "slow_slope_atr": slow_slope_atr,
                "entry_atr_to_median_180s": entry_atr_to_median_180s,
                "fast_slope_atr": fast_slope_atr,
                "signed_drift_fraction_180s": signed_drift_fraction_180s,
                "signed_drift_fraction_30s": signed_drift_fraction_30s,
                "rebound_decline_points_180s": rebound_decline_points_180s,
                "rebound_unrecovered_fraction_180s": rebound_unrecovered_fraction_180s,
                "signed_drift_fraction_300s": signed_drift_fraction_300s,
                "directional_efficiency_300s": directional_efficiency_300s,
                "prior_150s_directional_efficiency": prior_150s_directional_efficiency,
                "range_300s_atr": range_300s_atr,
                "fast_ema_advance_30s_atr": fast_ema_advance_30s_atr,
                "past150_up2_then_up5_fraction": past150_up2_then_up5_fraction,
                "last_30s_move_points": last_30s_move_points,
                "previous_parent_both_targets": previous_parent_both_targets,
            }.items()
        }

        parsed_avoid_metrics["atr_relative_delta5"] = _atr_relative_delta5(
            parsed_avoid_metrics["atr_delta_last5"], parsed_entry_atr
        )
        self.market_features.update(parsed_avoid_metrics)
        self.market_features.update(
            signed_drift_fraction_300s_status=signed_drift_fraction_300s_status,
            directional_efficiency_300s_status=directional_efficiency_300s_status,
            prior_150s_directional_efficiency_status=prior_150s_directional_efficiency_status,
            rebound_180s_status=rebound_180s_status,
            range_300s_atr_status=range_300s_atr_status,
            fast_ema_advance_30s_atr_status=fast_ema_advance_30s_atr_status,
            past150_up2_then_up5_fraction_status=past150_up2_then_up5_fraction_status,
            last_30s_status=last_30s_status,
        )
        self.market_features["entry_atr_slope"] = parsed_atr_slope
        self.market_features["entry_ema_gap_signed"] = parsed_ema_gap_signed
        self.market_features["momentum_delta_last3"] = parsed_momentum_delta_last3
        self.market_features["ema_gap_slope_points"] = parsed_ema_gap_slope_points
        self.market_features["green_ticks"] = parsed_green_ticks
        self.market_features["entry_atr"] = parsed_entry_atr
        self.market_features["adverse_recent_velocity"] = parsed_adverse_recent_velocity
        self.market_features["adverse_per_minute_last10"] = parsed_adverse_per_minute_last10
        self.market_features["adverse_points_session_high"] = parsed_adverse_points_session_high
        self.market_features["adverse_points_recent_high"] = parsed_adverse_points_recent_high
        if side is not None and str(side).strip():
            side_text = str(side).strip().upper()
            side_aliases = {
                "C": "C", "CE": "C", "CALL": "C",
                "P": "P", "PE": "P", "PUT": "P",
            }
            if side_text not in side_aliases:
                raise ValueError(f"side must be C/CE/CALL or P/PE/PUT when supplied, got {side!r}")
            self.market_features["side"] = side_aliases[side_text]
        self._market_features_updated = True

    def set_last_entry_reference(self, *, entry_time: datetime, entry_price: Optional[float] = None) -> None:
        if not isinstance(entry_time, datetime):
            raise TypeError(f"entry_time must be datetime, got {type(entry_time)}")
        self.last_entry_time = entry_time
        self.last_entry_price = None if entry_price is None else float(entry_price)

    def clear_last_entry_reference(self) -> None:
        self.last_entry_time = None
        self.last_entry_price = None

    def _is_expiry_day(self) -> bool:
        return bool(self.expiry_day_awareness_enabled and self.expiry_day_type == "EXPIRY")

    def _strict_feature_failure(self) -> Optional[str]:
        if not self.strict_feature_validation:
            return None
        if self.last_context is None:
            return "STRICT_FEATURE_VALIDATION_FAILED_MISSING_RUNTIME_CONTEXT"
        if not self._market_features_updated:
            return "STRICT_FEATURE_VALIDATION_FAILED_MARKET_FEATURES_NOT_UPDATED"
        if self.market_features["entry_atr_slope"] is None:
            return "STRICT_FEATURE_VALIDATION_FAILED_MISSING_ENTRY_ATR_SLOPE"
        if self.market_features["entry_ema_gap_signed"] is None:
            return "STRICT_FEATURE_VALIDATION_FAILED_MISSING_ENTRY_EMA_GAP_SIGNED"
        if self.entry_rules_mode == "ALLOW_LIST" and self.rule_set is not None:
            for feature_name in self.rule_set.required_runtime_features():
                if self.market_features.get(feature_name) is None:
                    return f"STRICT_FEATURE_VALIDATION_FAILED_MISSING_{feature_name.upper()}"
        return None

    def _build_features(self, *, previous_entry_time: Optional[datetime], allow_missing: bool = False) -> EmpiricalEntryFeatures:
        if self.last_context is None and not allow_missing:
            raise ValueError("Cannot build empirical features without runtime context")
        atr_slope = self.market_features["entry_atr_slope"]
        ema_gap_signed = self.market_features["entry_ema_gap_signed"]
        if not allow_missing and (atr_slope is None or ema_gap_signed is None):
            raise ValueError("Cannot build empirical features without entry_atr_slope and entry_ema_gap_signed")

        context_timestamp = getattr(self.last_context, "timestamp", None)
        entry_time_seconds: Optional[int] = None
        if isinstance(context_timestamp, datetime):
            entry_time_seconds = (
                context_timestamp.hour * 3600
                + context_timestamp.minute * 60
                + context_timestamp.second
            )

        is_first_entry = previous_entry_time is None
        seconds_since_last_entry: Optional[int] = None
        if not is_first_entry and isinstance(context_timestamp, datetime):
            delta = context_timestamp - previous_entry_time
            seconds_since_last_entry = int(delta.total_seconds())
            if seconds_since_last_entry < 0:
                if not allow_missing:
                    raise ValueError(f"Negative seconds_since_last_entry detected: {seconds_since_last_entry}")
                seconds_since_last_entry = None

        return EmpiricalEntryFeatures(
            entry_atr_slope=None if atr_slope is None else float(atr_slope),
            entry_ema_gap_signed=None if ema_gap_signed is None else float(ema_gap_signed),
            momentum_delta_last3=self.market_features.get("momentum_delta_last3"),
            ema_gap_slope_points=self.market_features.get("ema_gap_slope_points"),
            green_ticks=self.market_features.get("green_ticks"),
            seconds_since_last_entry=seconds_since_last_entry,
            entry_atr=self.market_features.get("entry_atr"),
            is_first_entry=is_first_entry,
            is_expiry_day=self._is_expiry_day(),
            entry_time_seconds=entry_time_seconds,
            adverse_recent_velocity=self.market_features.get("adverse_recent_velocity"),
            adverse_per_minute_last10=self.market_features.get("adverse_per_minute_last10"),
            adverse_points_session_high=self.market_features.get("adverse_points_session_high"),
            adverse_points_recent_high=self.market_features.get("adverse_points_recent_high"),
            atr_delta_last5=self.market_features.get("atr_delta_last5"),
            momentum_quality=self.market_features.get("momentum_quality"),
            adverse_per_trade_last5=self.market_features.get("adverse_per_trade_last5"),
            adverse_per_position_last5=self._position_adverse(context_timestamp) if self.c21_history else None,
            ema_gap_delta_last5=self.market_features.get("ema_gap_delta_last5"),
            ema_gap_delta_last3=self.market_features.get("ema_gap_delta_last3"),
            ema_fast_slope_points=self.market_features.get("ema_fast_slope_points"),
            ema_gap_over_atr=self.market_features.get("ema_gap_over_atr"),
            atr_pct_premium=self.market_features.get("atr_pct_premium"),
            price_above_fast_atr=self.market_features.get("price_above_fast_atr"),
            bearish_ema_share_180s=self.market_features.get("bearish_ema_share_180s"),
            price_range_position_180s=self.market_features.get("price_range_position_180s"),
            slow_slope_atr=self.market_features.get("slow_slope_atr"),
            entry_atr_to_median_180s=self.market_features.get("entry_atr_to_median_180s"),
            fast_slope_atr=self.market_features.get("fast_slope_atr"),
            signed_drift_fraction_180s=self.market_features.get("signed_drift_fraction_180s"),
            signed_drift_fraction_30s=self.market_features.get("signed_drift_fraction_30s"),
            rebound_decline_points_180s=self.market_features.get("rebound_decline_points_180s"),
            rebound_unrecovered_fraction_180s=self.market_features.get("rebound_unrecovered_fraction_180s"),
            signed_drift_fraction_300s=self.market_features.get("signed_drift_fraction_300s"),
            directional_efficiency_300s=self.market_features.get("directional_efficiency_300s"),
            prior_150s_directional_efficiency=self.market_features.get("prior_150s_directional_efficiency"),
            signed_drift_fraction_300s_status=self.market_features.get("signed_drift_fraction_300s_status"),
            directional_efficiency_300s_status=self.market_features.get("directional_efficiency_300s_status"),
            prior_150s_directional_efficiency_status=self.market_features.get("prior_150s_directional_efficiency_status"),
            rebound_180s_status=self.market_features.get("rebound_180s_status"),
            range_300s_atr=self.market_features.get("range_300s_atr"),
            range_300s_atr_status=self.market_features.get("range_300s_atr_status"),
            fast_ema_advance_30s_atr=self.market_features.get("fast_ema_advance_30s_atr"),
            fast_ema_advance_30s_atr_status=self.market_features.get("fast_ema_advance_30s_atr_status"),
            past150_up2_then_up5_fraction=self.market_features.get("past150_up2_then_up5_fraction"),
            past150_up2_then_up5_fraction_status=self.market_features.get("past150_up2_then_up5_fraction_status"),
            last_30s_move_points=self.market_features.get("last_30s_move_points"),
            last_30s_status=self.market_features.get("last_30s_status"),
            previous_parent_both_targets=self.market_features.get("previous_parent_both_targets"),
            side=self.market_features.get("side"),
        )

    def _disabled_observation_telemetry(
        self,
        *,
        base_lots: int,
        entry_decision_id: Optional[str],
        previous_entry_time: Optional[datetime],
    ) -> Dict[str, Any]:
        """Build non-blocking entry telemetry while EPE permission is disabled.

        Permission remains bypassed, but runtime context, entry spacing and the
        latest market-feature snapshot are still emitted for analysis. Missing
        observational inputs are reported explicitly and never block entry.
        """
        context_timestamp = getattr(self.last_context, "timestamp", None)
        is_first_entry = previous_entry_time is None
        entry_time_seconds: Optional[int] = None
        seconds_since_last_entry: Optional[int] = None
        spacing_status = "FIRST_ENTRY" if is_first_entry else "UNAVAILABLE"
        telemetry_warnings: List[str] = []

        if isinstance(context_timestamp, datetime):
            entry_time_seconds = (
                context_timestamp.hour * 3600
                + context_timestamp.minute * 60
                + context_timestamp.second
            )
            if not is_first_entry:
                delta_seconds = int((context_timestamp - previous_entry_time).total_seconds())
                if delta_seconds >= 0:
                    seconds_since_last_entry = delta_seconds
                    spacing_status = "AVAILABLE"
                else:
                    spacing_status = "NEGATIVE_DELTA"
                    telemetry_warnings.append(
                        f"NEGATIVE_SECONDS_SINCE_LAST_ENTRY:{delta_seconds}"
                    )
        elif self.last_context is None:
            spacing_status = "MISSING_RUNTIME_CONTEXT" if not is_first_entry else "FIRST_ENTRY_MISSING_RUNTIME_CONTEXT"
            telemetry_warnings.append("MISSING_RUNTIME_CONTEXT")
        else:
            spacing_status = "INVALID_CONTEXT_TIMESTAMP" if not is_first_entry else "FIRST_ENTRY_INVALID_CONTEXT_TIMESTAMP"
            telemetry_warnings.append("INVALID_CONTEXT_TIMESTAMP")

        market_features_updated = bool(self._market_features_updated)
        if not market_features_updated:
            telemetry_warnings.append("MARKET_FEATURES_NOT_UPDATED")

        return {
            "schema_version": self.DECISION_SCHEMA_VERSION,
            "enabled": False,
            "entry_rules_mode": self.entry_rules_mode,
            "entry_rule_matched": False,
            "entry_classification": "EPE_DISABLED",
            "matched_entry_rule_id": None,
            "entry_rule_execution_effect": "NONE",
            "permission_source": "BASELINE",
            "telemetry_observation_enabled": True,
            "permission_evaluation_bypassed": True,
            "entry_decision_id": entry_decision_id,
            "market_features_updated": market_features_updated,
            "is_first_entry": is_first_entry,
            "first_entry_ignore_time_space": bool(
                is_first_entry and self.first_entry_ignore_time_space
            ),
            "seconds_since_last_entry": seconds_since_last_entry,
            "seconds_since_last_entry_status": spacing_status,
            "entry_time_seconds": entry_time_seconds,
            "entry_atr_slope": self.market_features.get("entry_atr_slope"),
            "entry_ema_gap_signed": self.market_features.get("entry_ema_gap_signed"),
            "momentum_delta_last3": self.market_features.get("momentum_delta_last3"),
            "ema_gap_slope_points": self.market_features.get("ema_gap_slope_points"),
            "green_ticks": self.market_features.get("green_ticks"),
            "entry_atr": self.market_features.get("entry_atr"),
            "adverse_recent_velocity": self.market_features.get("adverse_recent_velocity"),
            "adverse_per_minute_last10": self.market_features.get("adverse_per_minute_last10"),
            "atr_delta_last5": self.market_features.get("atr_delta_last5"),
            "atr_relative_delta5": self.market_features.get("atr_relative_delta5"),
            "momentum_quality": self.market_features.get("momentum_quality"),
            "adverse_per_trade_last5": self.market_features.get("adverse_per_trade_last5"),
            "ema_gap_delta_last5": self.market_features.get("ema_gap_delta_last5"),
            "ema_gap_delta_last3": self.market_features.get("ema_gap_delta_last3"),
            "ema_fast_slope_points": self.market_features.get("ema_fast_slope_points"),
            "adverse_points_session_high": self.market_features.get("adverse_points_session_high"),
            "adverse_points_recent_high": self.market_features.get("adverse_points_recent_high"),
            "side": self.market_features.get("side"),
            "avoid_rules_enabled": False,
            "avoid_action": "NOT_EVALUATED_EPE_DISABLED",
            "avoid_rule_ids": [],
            "avoid_reasons": [],
            "avoid_unresolved": [],
            "avoid_warning_rule_ids": [],
            "avoid_warning_reasons": [],
            "avoid_max_lots_cap": None,
            "avoid_size_scalar": None,
            "is_expiry_day": self._is_expiry_day(),
            "rule_id": "EMPIRICAL_ENTRY_PERMISSION_DISABLED",
            "final_action": "ALLOW_BYPASS",
            "lot_multiplier": 1.0,
            "requested_lots": int(base_lots),
            "base_lots": int(base_lots),
            "approved_lots": int(base_lots),
            "final_scalar": 1.0,
            "telemetry_warnings": telemetry_warnings,
        }

    def _decision(
        self,
        *,
        allowed: bool,
        lots: int,
        bsl_points: Optional[float],
        state: str,
        reason: str,
        telemetry: Dict[str, Any],
        size_scalar: float,
    ) -> EntryDecision:
        decision_telemetry = dict(telemetry or {})
        decision_telemetry["schema_version"] = self.DECISION_SCHEMA_VERSION
        decision_telemetry.setdefault(
            "final_action",
            "ALLOW" if bool(allowed) else "BLOCK",
        )
        decision_telemetry["final_reason"] = str(reason)
        decision_telemetry["approved_lots"] = int(lots)
        decision_telemetry["approved_bsl_points"] = (
            None if bsl_points is None else float(bsl_points)
        )
        decision_telemetry.setdefault("final_scalar", float(size_scalar))
        decision = EntryDecision(
            allowed=bool(allowed),
            lots=int(lots),
            bsl_points=bsl_points,
            state=str(state),
            reason=str(reason),
            telemetry=decision_telemetry,
            size_scalar=float(size_scalar),
        )
        self.last_decision = decision
        return decision

    defer_rule_audit = False
    pending_rule_audit: Optional[EntryRuleAudit] = None
    last_permission_duration_ns: Optional[int] = None

    def evaluate_entry(
        self, base_lots: int, base_bsl_points: Optional[float] = None,
        entry_decision_id: Optional[str] = None, *,
        working_entry: Optional[WorkingEntryCheck] = None,
        market_window=None, tick_count: int = 0, parent_review=None,
    ) -> EntryDecision:
        self.pending_rule_audit = None
        self.last_permission_duration_ns = None
        started = perf_counter_ns() if self.defer_rule_audit else None
        try:
            decision = self._evaluate_entry(base_lots, base_bsl_points, entry_decision_id, working_entry)
            if not decision.allowed or working_entry is not None:
                return decision
            if (self.file_policy and
                    decision.telemetry.get("matched_entry_rule_id") == self.file_policy["parent_rule"]):
                if parent_review is None:
                    raise ValueError("F38-B requires the strategy's PARENT review")
                info = parent_review(decision, self.last_context)
                if info is not None:
                    decision.telemetry["parent_protection"] = info
                    if info["signal"]:
                        return self._file_veto(decision, info["signal"])
            elif self.file_apple_protection:
                return self._apply_file_apple_protection(decision, market_window, tick_count)
            return decision
        finally:
            if started is not None:
                self.last_permission_duration_ns = perf_counter_ns() - started

    def _apply_file_apple_protection(self, decision, window, tick_count):
        """Gate E1. Only an otherwise permitted initial APPLE BUY can be vetoed."""
        spec = self.avoid_rule_set.apple_spec
        meta = decision.telemetry
        if meta.get("matched_entry_rule_id") != spec["apple_target"]:
            return decision
        if window is None or self.last_context is None or window.last != self.last_context.timestamp:
            meta["apple_protection"] = {"history_status": "unavailable"}
            return decision

        # Use only the current strategy window. No cooldown or changes to sizing.
        info = measure_apple(window, tick_count, meta, spec)
        meta["apple_protection"] = observation_metrics(info)
        if not (info["match_1d"] or info["match_2c"]):
            return decision
        return self._file_veto(decision, "APPLE_1D" if info["match_1d"] else "APPLE_2C")

    def _file_veto(self, decision, veto):
        meta = decision.telemetry
        return self._decision(
            allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
            reason=f"AVOID_RULE_BLOCK:{veto}", size_scalar=0.0,
            telemetry=dict(meta, permission_source="AVOID_RULE", final_action="BLOCK",
                           final_scalar=0.0, avoid_action="BLOCK", avoid_rule_ids=[veto],
                           avoid_reasons=[veto]),
        )

    def _evaluate_entry(
        self, base_lots: int, base_bsl_points: Optional[float],
        entry_decision_id: Optional[str], working_entry: Optional[WorkingEntryCheck],
    ) -> EntryDecision:
        base_lots_int = int(base_lots or 0)
        previous_entry_time = (
            self.last_entry_time if working_entry is None else working_entry.previous_entry_time
        )
        if not self.enabled:
            return self._decision(
                allowed=True,
                lots=base_lots_int,
                bsl_points=base_bsl_points,
                state="DISABLED",
                reason="EMPIRICAL_ENTRY_PERMISSION_DISABLED",
                telemetry=self._disabled_observation_telemetry(
                    base_lots=base_lots_int,
                    entry_decision_id=entry_decision_id,
                    previous_entry_time=previous_entry_time,
                ),
                size_scalar=1.0,
            )

        if base_lots_int <= 0:
            return self._decision(
                allowed=False,
                lots=0,
                bsl_points=base_bsl_points,
                state="BLOCK",
                reason="BASE_LOTS_NOT_POSITIVE",
                telemetry={
                    "enabled": True,
                    "entry_rules_mode": self.entry_rules_mode,
                    "entry_rule_matched": False,
                    "entry_classification": "NOT_EVALUATED",
                    "matched_entry_rule_id": None,
                    "entry_rule_execution_effect": "NONE",
                    "permission_source": "SYSTEM_INTEGRITY",
                    "entry_decision_id": entry_decision_id,
                    "rule_id": "BASE_LOTS_NOT_POSITIVE",
                    "base_lots": base_lots_int,
                    "approved_lots": 0,
                    "avoid_rules_enabled": bool(self.avoid_rules_enabled),
                    "avoid_action": "NOT_EVALUATED_BASE_LOTS_NOT_POSITIVE",
                    "avoid_rule_ids": [],
                    "avoid_reasons": [],
                    "avoid_unresolved": [],
                    "avoid_warning_rule_ids": [],
                    "avoid_warning_reasons": [],
                    "avoid_max_lots_cap": None,
                    "avoid_size_scalar": None,
                },
                size_scalar=0.0,
            )

        # First-entry eligibility is a permission question only in legacy
        # ALLOW_LIST mode. CLASSIFY_ONLY never lets allow_first_entry block a
        # baseline trade; it affects the positive classification result only.
        if (
            self.entry_rules_mode == "ALLOW_LIST"
            and previous_entry_time is None
            and self.rule_set is not None
            and not self.rule_set.has_first_entry_eligible_rules()
        ):
            return self._decision(
                allowed=False,
                lots=0,
                bsl_points=base_bsl_points,
                state="BLOCK",
                reason="NO_FIRST_ENTRY_RULE_ELIGIBLE",
                telemetry={
                    "enabled": True,
                    "entry_rules_mode": self.entry_rules_mode,
                    "entry_rule_matched": False,
                    "entry_classification": "NOT_EVALUATED",
                    "matched_entry_rule_id": None,
                    "entry_rule_execution_effect": "PERMISSION_GATE",
                    "permission_source": "ENTRY_RULES",
                    "entry_decision_id": entry_decision_id,
                    "rule_id": "NO_FIRST_ENTRY_RULE_ELIGIBLE",
                    "base_lots": base_lots_int,
                    "approved_lots": 0,
                    "market_features_updated": self._market_features_updated,
                    "is_first_entry": True,
                    "first_entry_ignore_time_space": bool(self.first_entry_ignore_time_space),
                    "entry_atr_slope": self.market_features.get("entry_atr_slope"),
                    "entry_ema_gap_signed": self.market_features.get("entry_ema_gap_signed"),
                    "momentum_delta_last3": self.market_features.get("momentum_delta_last3"),
                    "ema_gap_slope_points": self.market_features.get("ema_gap_slope_points"),
                    "green_ticks": self.market_features.get("green_ticks"),
                    "entry_atr": self.market_features.get("entry_atr"),
                    "adverse_recent_velocity": self.market_features.get("adverse_recent_velocity"),
                    "adverse_per_minute_last10": self.market_features.get("adverse_per_minute_last10"),
                    "atr_delta_last5": self.market_features.get("atr_delta_last5"),
                    "atr_relative_delta5": self.market_features.get("atr_relative_delta5"),
                    "momentum_quality": self.market_features.get("momentum_quality"),
                    "adverse_per_trade_last5": self.market_features.get("adverse_per_trade_last5"),
                    "ema_gap_delta_last5": self.market_features.get("ema_gap_delta_last5"),
                    "ema_gap_delta_last3": self.market_features.get("ema_gap_delta_last3"),
                    "ema_fast_slope_points": self.market_features.get("ema_fast_slope_points"),
                    "adverse_points_session_high": self.market_features.get("adverse_points_session_high"),
                    "adverse_points_recent_high": self.market_features.get("adverse_points_recent_high"),
                    "side": self.market_features.get("side"),
                    "final_action": "BLOCK",
                    "final_scalar": 0.0,
                    "avoid_rules_enabled": bool(self.avoid_rules_enabled),
                    "avoid_action": "NOT_EVALUATED_NO_FIRST_ENTRY_RULE",
                    "avoid_rule_ids": [],
                    "avoid_reasons": [],
                    "avoid_unresolved": [],
                    "avoid_warning_rule_ids": [],
                    "avoid_warning_reasons": [],
                    "avoid_max_lots_cap": None,
                    "avoid_size_scalar": None,
                },
                size_scalar=0.0,
            )

        strict_failure = self._strict_feature_failure()
        if strict_failure is not None and self.entry_rules_mode == "ALLOW_LIST":
            return self._decision(
                allowed=False,
                lots=0,
                bsl_points=base_bsl_points,
                state="BLOCK",
                reason=strict_failure,
                telemetry={
                    "enabled": True,
                    "entry_rules_mode": self.entry_rules_mode,
                    "entry_rule_matched": False,
                    "entry_classification": "UNRESOLVED",
                    "matched_entry_rule_id": None,
                    "entry_rule_execution_effect": "NONE",
                    "permission_source": "SYSTEM_INTEGRITY",
                    "entry_decision_id": entry_decision_id,
                    "rule_id": strict_failure,
                    "base_lots": base_lots_int,
                    "approved_lots": 0,
                    "market_features_updated": self._market_features_updated,
                    "entry_atr_slope": self.market_features.get("entry_atr_slope"),
                    "entry_ema_gap_signed": self.market_features.get("entry_ema_gap_signed"),
                    "momentum_delta_last3": self.market_features.get("momentum_delta_last3"),
                    "ema_gap_slope_points": self.market_features.get("ema_gap_slope_points"),
                    "green_ticks": self.market_features.get("green_ticks"),
                    "entry_atr": self.market_features.get("entry_atr"),
                    "adverse_recent_velocity": self.market_features.get("adverse_recent_velocity"),
                    "adverse_per_minute_last10": self.market_features.get("adverse_per_minute_last10"),
                    "atr_delta_last5": self.market_features.get("atr_delta_last5"),
                    "atr_relative_delta5": self.market_features.get("atr_relative_delta5"),
                    "momentum_quality": self.market_features.get("momentum_quality"),
                    "adverse_per_trade_last5": self.market_features.get("adverse_per_trade_last5"),
                    "ema_gap_delta_last5": self.market_features.get("ema_gap_delta_last5"),
                    "ema_gap_delta_last3": self.market_features.get("ema_gap_delta_last3"),
                    "ema_fast_slope_points": self.market_features.get("ema_fast_slope_points"),
                    "adverse_points_session_high": self.market_features.get("adverse_points_session_high"),
                    "adverse_points_recent_high": self.market_features.get("adverse_points_recent_high"),
                    "side": self.market_features.get("side"),
                    "avoid_rules_enabled": bool(self.avoid_rules_enabled),
                    "avoid_action": "NOT_EVALUATED_STRICT_FEATURE_FAILURE",
                    "avoid_rule_ids": [],
                    "avoid_reasons": [],
                    "avoid_unresolved": [],
                    "avoid_warning_rule_ids": [],
                    "avoid_warning_reasons": [],
                    "avoid_max_lots_cap": None,
                    "avoid_size_scalar": None,
                },
                size_scalar=0.0,
            )

        if self.rule_set is None:
            raise RuntimeError("EPE enabled but CSV rule set is not loaded")

        # CLASSIFY_ONLY keeps missing telemetry explicit and non-blocking.
        # Entry rows cannot classify when required inputs are absent, while each
        # Avoid row applies its own unresolved_policy. No values are fabricated.
        features = self._build_features(
            previous_entry_time=previous_entry_time,
            allow_missing=self.entry_rules_mode == "CLASSIFY_ONLY",
        )
        if self.defer_rule_audit:
            matched = self.rule_set.match(features)
            rule_match_funnel = None
            self.pending_rule_audit = EntryRuleAudit(
                features, self.rule_set,
                self.avoid_rule_set if self.avoid_rules_enabled else None,
                matched.rule_id if matched is not None else None,
                entry_decision_id, self.last_context.timestamp if self.last_context is not None else None,
                base_lots_int,
                self._rule_match_funnel,
            )
        else:
            matched, rule_match_funnel = self.rule_set.match_with_funnel(features)
            self._record_rule_match_funnel(rule_match_funnel, entry_decision_id=entry_decision_id)

        base_telemetry = {
            "schema_version": self.DECISION_SCHEMA_VERSION,
            "enabled": True,
            "entry_rules_mode": self.entry_rules_mode,
            "entry_decision_id": entry_decision_id,
            "market_features_updated": self._market_features_updated,
            "is_first_entry": features.is_first_entry,
            "first_entry_ignore_time_space": bool(features.is_first_entry and self.first_entry_ignore_time_space),
            "seconds_since_last_entry": features.seconds_since_last_entry,
            "entry_time_seconds": features.entry_time_seconds,
            "entry_atr_slope": features.entry_atr_slope,
            "entry_ema_gap_signed": features.entry_ema_gap_signed,
            "momentum_delta_last3": features.momentum_delta_last3,
            "ema_gap_slope_points": features.ema_gap_slope_points,
            "green_ticks": features.green_ticks,
            "entry_atr": features.entry_atr,
            "adverse_recent_velocity": features.adverse_recent_velocity,
            "adverse_per_minute_last10": features.adverse_per_minute_last10,
            "atr_delta_last5": features.atr_delta_last5,
            "atr_relative_delta5": features.atr_relative_delta5,
            "momentum_quality": features.momentum_quality,
            "adverse_per_trade_last5": features.adverse_per_trade_last5,
            "ema_gap_delta_last5": features.ema_gap_delta_last5,
            "ema_gap_delta_last3": features.ema_gap_delta_last3,
            "ema_fast_slope_points": features.ema_fast_slope_points,
            "price_above_fast_atr": features.price_above_fast_atr,
            "bearish_ema_share_180s": features.bearish_ema_share_180s,
            "price_range_position_180s": features.price_range_position_180s,
            "slow_slope_atr": features.slow_slope_atr,
            "entry_atr_to_median_180s": features.entry_atr_to_median_180s,
            "fast_slope_atr": features.fast_slope_atr,
            "signed_drift_fraction_180s": features.signed_drift_fraction_180s,
            "signed_drift_fraction_30s": features.signed_drift_fraction_30s,
            "rebound_decline_points_180s": features.rebound_decline_points_180s,
            "rebound_unrecovered_fraction_180s": features.rebound_unrecovered_fraction_180s,
            **features.entry_quality_telemetry(),
            "session_high_drawdown": features.session_high_drawdown,
            "recent_high_distance_atr": features.recent_high_distance_atr,
            "adverse_points_session_high": features.adverse_points_session_high,
            "adverse_points_recent_high": features.adverse_points_recent_high,
            "side": features.side,
            "avoid_rules_enabled": bool(self.avoid_rules_enabled),
            "is_expiry_day": features.is_expiry_day,
            "base_lots": base_lots_int,
            **({"rule_match_funnel": rule_match_funnel} if rule_match_funnel is not None
               else {"entry_rules_evaluated": True}),
            "classification_unresolved": bool(strict_failure),
            "telemetry_warnings": [] if strict_failure is None else [strict_failure],
            **self._shadow_filter_telemetry(features),
        }

        matched_rule_id = matched.rule_id if matched is not None else None
        entry_classification = (
            "ENTRY_RULE_MATCH" if matched is not None else "BASELINE_UNCLASSIFIED"
        )
        avoid_match_target = matched_rule_id or "BASELINE_UNCLASSIFIED"

        avoid_decision: Optional[AvoidRuleDecision] = None
        if self.avoid_rules_enabled:
            if self.avoid_rule_set is None:
                raise RuntimeError("AvoidRules enabled but CSV avoid rule set is not loaded")
            avoid_decision = self.avoid_rule_set.evaluate(
                features,
                matched_entry_rule_id=avoid_match_target,
                base_lots=base_lots_int,
                detailed=not self.defer_rule_audit,
            )
            p1_rows = [row for row in self.avoid_rule_set.decision_rows
                       if row.avoid_rule_id == "AVOID_RESEARCH_P1_FALLING_ATR_GAP"]
            if p1_rows and not avoid_decision.blocked:
                row = p1_rows[0]
                if avoid_match_target == row.applies_to_entry_rule:
                    drift = getattr(self, "p1_signed_drift_fraction", None)
                    inputs = (drift, features.entry_atr_slope, features.atr_relative_delta5,
                              features.ema_gap_over_atr)
                    valid = all(value is not None and math.isfinite(value) for value in inputs)
                    initial = (valid and drift <= -0.35
                               and features.entry_atr_slope >= row.entry_atr_slope_min
                               and features.atr_relative_delta5 >= row.atr_relative_delta5_min
                               and features.ema_gap_over_atr >= row.ema_gap_over_atr_min)
                    if initial:
                        self.p1_requalification_armed = True
                    if initial or getattr(self, "p1_requalification_armed", False):
                        reason = "FALLING_PRICE_VETO" if initial else "AWAITING_EMA_REQUALIFICATION"
                        telemetry = dict(avoid_decision.telemetry, avoid_action="BLOCK",
                                         avoid_rule_ids=[row.avoid_rule_id], avoid_reasons=[reason])
                        avoid_decision = replace(avoid_decision, action="BLOCK",
                                                 matched_rule_ids=(row.avoid_rule_id,),
                                                 matched_reasons=(reason,), telemetry=telemetry)
            if avoid_decision.blocked:
                blocked_rule = (
                    avoid_decision.matched_rule_ids[0]
                    if avoid_decision.matched_rule_ids
                    else "UNKNOWN"
                )
                return self._decision(
                    allowed=False,
                    lots=0,
                    bsl_points=base_bsl_points,
                    state="BLOCK",
                    reason=f"AVOID_RULE_BLOCK:{blocked_rule}",
                    telemetry={
                        **base_telemetry,
                        "entry_rules_mode": self.entry_rules_mode,
                        "entry_rule_matched": matched is not None,
                        "entry_classification": entry_classification,
                        "matched_entry_rule_id": matched_rule_id,
                        "entry_rule_execution_effect": "NONE",
                        "permission_source": "AVOID_RULE",
                        "rule_id": matched_rule_id or "BASELINE_UNCLASSIFIED",
                        "rule_priority": matched.priority if matched is not None else None,
                        "allow_first_entry": matched.allow_first_entry if matched is not None else None,
                        "lot_multiplier": matched.lot_multiplier if matched is not None else None,
                        "requested_lots": base_lots_int,
                        "approved_lots": 0,
                        "final_action": "BLOCK",
                        "final_scalar": 0.0,
                        **avoid_decision.telemetry,
                    },
                    size_scalar=0.0,
                )

        avoid_telemetry = avoid_decision.telemetry if avoid_decision is not None else {
            "avoid_rules_enabled": bool(self.avoid_rules_enabled),
            "avoid_action": "DISABLED" if not self.avoid_rules_enabled else "NONE",
            "avoid_rule_ids": [],
            "avoid_reasons": [],
            "avoid_unresolved": [],
            "avoid_warning_rule_ids": [],
            "avoid_warning_reasons": [],
            "avoid_max_lots_cap": None,
            "avoid_size_scalar": None,
            "avoid_rule_funnel": {
                "schema_version": CsvAvoidRuleSet.FUNNEL_SCHEMA_VERSION,
                "stage_order": list(CsvAvoidRuleSet.FUNNEL_STAGE_ORDER),
                "matched_entry_rule_id": avoid_match_target,
                "active_rule_count": 0,
                "matched_rule_ids": [],
                "rules": [],
            },
        }

        if self.entry_rules_mode == "CLASSIFY_ONLY":
            if avoid_decision is not None and avoid_decision.reduced:
                raise RuntimeError(
                    "CLASSIFY_ONLY encountered REDUCE_SIZE at runtime; "
                    "sizing belongs to ManageRules"
                )

            classification_reason = (
                f"ENTRY_RULE_CLASSIFIED:{matched_rule_id}"
                if matched is not None
                else "BASELINE_UNCLASSIFIED"
            )
            return self._decision(
                allowed=True,
                lots=base_lots_int,
                bsl_points=base_bsl_points,
                state="ALLOW",
                reason=classification_reason,
                telemetry={
                    **base_telemetry,
                    "entry_rules_mode": "CLASSIFY_ONLY",
                    "entry_rule_matched": matched is not None,
                    "entry_classification": entry_classification,
                    "matched_entry_rule_id": matched_rule_id,
                    "entry_rule_execution_effect": "NONE",
                    "permission_source": "BASELINE",
                    "rule_id": matched_rule_id or "BASELINE_UNCLASSIFIED",
                    "rule_priority": matched.priority if matched is not None else None,
                    "allow_first_entry": matched.allow_first_entry if matched is not None else None,
                    "lot_multiplier": matched.lot_multiplier if matched is not None else None,
                    "requested_lots": base_lots_int,
                    "approved_lots": base_lots_int,
                    "final_action": "ALLOW_BASELINE",
                    "final_scalar": 1.0,
                    **avoid_telemetry,
                },
                size_scalar=1.0,
            )

        # Backward-compatible exclusive allow-list mode.
        if matched is None:
            state = "PROBE" if self.default_unmatched_action == "PROBE" else "BLOCK"
            return self._decision(
                allowed=False,
                lots=0,
                bsl_points=base_bsl_points,
                state=state,
                reason="NO_EMPIRICAL_CSV_RULE_MATCH",
                telemetry={
                    **base_telemetry,
                    "entry_rules_mode": "ALLOW_LIST",
                    "entry_rule_matched": False,
                    "entry_classification": "BASELINE_UNCLASSIFIED",
                    "matched_entry_rule_id": None,
                    "entry_rule_execution_effect": "PERMISSION_GATE",
                    "permission_source": "ENTRY_RULES",
                    "rule_id": "NO_EMPIRICAL_CSV_RULE_MATCH",
                    "rule_priority": None,
                    "allow_first_entry": None,
                    "final_action": self.default_unmatched_action,
                    "lot_multiplier": None,
                    "requested_lots": 0,
                    "final_scalar": 0.0,
                    "approved_lots": 0,
                    **avoid_telemetry,
                },
                size_scalar=0.0,
            )

        requested_lots = int(base_lots_int * float(matched.lot_multiplier))
        final_lots = min(requested_lots, self.first_entry_max_lots) if features.is_first_entry else requested_lots
        avoid_size_scalar = None
        avoid_max_lots_cap = None
        if avoid_decision is not None and avoid_decision.reduced:
            avoid_size_scalar = avoid_decision.size_scalar
            avoid_max_lots_cap = avoid_decision.max_lots_cap
            if avoid_size_scalar is not None:
                final_lots = int(final_lots * float(avoid_size_scalar))
            if avoid_max_lots_cap is not None:
                final_lots = min(final_lots, int(avoid_max_lots_cap))
        final_lots = max(0, final_lots)
        final_scalar = float(final_lots) / float(base_lots_int) if base_lots_int > 0 else 0.0

        return self._decision(
            allowed=final_lots > 0,
            lots=final_lots,
            bsl_points=base_bsl_points,
            state="ALLOW" if final_lots > 0 else "BLOCK",
            reason=matched.rule_id if final_lots > 0 else "MATCHED_RULE_APPROVED_ZERO_LOTS",
            telemetry={
                **base_telemetry,
                "entry_rules_mode": "ALLOW_LIST",
                "entry_rule_matched": True,
                "entry_classification": "ENTRY_RULE_MATCH",
                "matched_entry_rule_id": matched.rule_id,
                "entry_rule_execution_effect": "PERMISSION_AND_SIZE",
                "permission_source": "ENTRY_RULES",
                "rule_id": matched.rule_id,
                "rule_priority": matched.priority,
                "allow_first_entry": matched.allow_first_entry,
                "lot_multiplier": matched.lot_multiplier,
                "requested_lots": requested_lots,
                "approved_lots": final_lots,
                "final_action": "ALLOW" if final_lots > 0 else "BLOCK",
                "final_scalar": final_scalar,
                **avoid_telemetry,
            },
            size_scalar=final_scalar,
        )
