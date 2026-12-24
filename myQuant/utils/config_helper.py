"""
config_helper.py - Configuration helpers (SSOT via config.defaults)
Enforces: create -> validate -> freeze (MappingProxyType) workflow.
"""
from typing import Dict, Any, Union, cast
from copy import deepcopy
from types import MappingProxyType
from enum import Enum
import logging
import json
import hashlib
import math
import re
import os
from pathlib import Path
import pytz

logger = logging.getLogger(__name__)

from myQuant.config.defaults import (
    COMMON_CONFIG,
    F38_B_POLICY,
    F38_B_SPECIAL_RESERVE,
    GUI_PAPER_DUMMY_CAPITAL,
    STANDARD_FILE_POLICY,
    MIN_ENTRY_HEALTHY_TICKS,
    PROFILE_CONFIG,
)
from myQuant.utils.contract_snapshot import (
    assert_contract_snapshot_fresh,
    contract_snapshot_errors,
)
from myQuant.utils.trading_scope import trading_scope_errors

# Import Angel One compatibility validation
try:
    from exchange_mapper import validate_exchange_compatibility
except ImportError:
    # Fallback if exchange_mapper not available
    def validate_exchange_compatibility(exchange_code, symbol=None):
        """Fallback validation - just check basic exchange codes"""
        valid_exchanges = ['NFO', 'NSE', 'BFO']
        if exchange_code not in valid_exchanges:
            raise ValueError(f"Invalid exchange code: {exchange_code}")
        return True

MISSING = object()

class RunProfile(str, Enum):
    FILE_PAPER = "FILE_PAPER"
    STREAM_PAPER = "STREAM_PAPER"
    STREAM_LIVE = "STREAM_LIVE"

def _resolve_runtime_csv_path(csv_path: Any, *, field_name: str) -> Path:
    """Resolve runtime CSV paths with the same project-root contract.

    Search order for relative paths:
    1. current working directory
    2. project root, derived from myQuant/utils/config_helper.py

    The returned path may not exist; callers decide whether absence is fatal.
    """
    raw_text = str(csv_path).strip()
    if not raw_text:
        raise ValueError(f"{field_name} cannot be blank")

    raw = Path(raw_text)
    if raw.is_absolute():
        return raw

    project_root = Path(__file__).resolve().parents[2]
    for candidate in (Path.cwd() / raw, project_root / raw):
        if candidate.exists():
            return candidate.resolve()

    return (project_root / raw).resolve()


def resolve_empirical_entry_rules_csv_path(csv_path: Any) -> Path:
    """Resolve empirical EntryRules.csv path using the EPE runtime contract."""
    return _resolve_runtime_csv_path(
        csv_path,
        field_name="empirical_entry_permission.rules_csv_path",
    )


def resolve_empirical_avoid_rules_csv_path(csv_path: Any) -> Path:
    """Resolve empirical AvoidRules.csv path using the EPE runtime contract."""
    return _resolve_runtime_csv_path(
        csv_path,
        field_name="empirical_entry_permission.avoid_rules_csv_path",
    )

def create_config_from_defaults(
    profile: RunProfile, *, file_policy: str = STANDARD_FILE_POLICY,
) -> Dict[str, Any]:
    """Return a mutable, detached configuration for an explicit run profile."""
    if not isinstance(profile, RunProfile):
        raise TypeError(
            "create_config_from_defaults requires an explicit RunProfile"
        )
    if not isinstance(COMMON_CONFIG, dict):
        raise RuntimeError("COMMON_CONFIG missing or invalid")
    if profile.value not in PROFILE_CONFIG:
        raise RuntimeError(
            f"PROFILE_CONFIG missing required profile: {profile.value}"
        )

    config = deepcopy(COMMON_CONFIG)
    config.update(deepcopy(PROFILE_CONFIG[profile.value]))
    if file_policy != STANDARD_FILE_POLICY:
        if profile is not RunProfile.FILE_PAPER or file_policy != F38_B_POLICY["name"]:
            raise ValueError("Unknown file policy or invalid profile. F38-B requires FILE_PAPER.")
        config["file_policy"] = deepcopy(F38_B_POLICY)
        config["file_apple_protection"] = True
        config["risk"]["zone_sizing"].update(enabled=True, special_reserve=F38_B_SPECIAL_RESERVE)
        config["capital"]["dummy_capital"] = GUI_PAPER_DUMMY_CAPITAL
    return config


def _validate_run_profile(cfg: Dict[str, Any]) -> list[str]:
    """Collect every run-profile firewall violation without short-circuiting."""
    errors: list[str] = []

    for legacy_key in ("mode", "paper_trading", "live", "datasimulation"):
        if legacy_key in cfg:
            errors.append(f"Forbidden legacy key: {legacy_key}")

    if "run_profile" not in cfg:
        errors.append("Missing required key: run_profile")
        return errors

    raw_profile = cfg["run_profile"]
    try:
        profile = RunProfile(raw_profile)
    except (TypeError, ValueError):
        errors.append(f"Invalid run_profile: {raw_profile!r}")
        return errors

    if "file_apple_protection" in cfg:
        if profile is not RunProfile.FILE_PAPER:
            errors.append("file_apple_protection is only supported for FILE_PAPER")
        elif not isinstance(cfg["file_apple_protection"], bool):
            errors.append("file_apple_protection must be boolean")

    if "paper_one_hour_limit" in cfg:
        if profile is not RunProfile.STREAM_PAPER:
            errors.append("paper_one_hour_limit is only supported for STREAM_PAPER")
        elif not isinstance(cfg["paper_one_hour_limit"], bool):
            errors.append("paper_one_hour_limit must be boolean")

    required_sections = ("data_source", "execution", "capital")
    for section in required_sections:
        if section not in cfg:
            errors.append(
                f"{profile.value} requires section: {section}"
            )
        elif not isinstance(cfg[section], dict):
            errors.append(
                f"{profile.value} requires {section} to be a dictionary"
            )

    if not all(
        section in cfg and isinstance(cfg[section], dict)
        for section in required_sections
    ):
        return errors

    data_source = cfg["data_source"]
    execution = cfg["execution"]
    capital = cfg["capital"]

    for section_name, section in (
        ("data_source", data_source),
        ("execution", execution),
        ("capital", capital),
    ):
        if "kind" not in section:
            errors.append(
                f"{profile.value} requires {section_name}.kind"
            )

    if profile is RunProfile.FILE_PAPER:
        if "kind" in data_source and data_source["kind"] != "FILE":
            errors.append("FILE_PAPER requires data_source.kind == FILE")
        if "kind" in execution and execution["kind"] != "PAPER":
            errors.append("FILE_PAPER requires execution.kind == PAPER")
        if "kind" in capital and capital["kind"] != "DUMMY":
            errors.append("FILE_PAPER requires capital.kind == DUMMY")
        if "dummy_capital" not in capital:
            errors.append("FILE_PAPER requires capital.dummy_capital")
        if "broker_market_data" in cfg:
            errors.append("FILE_PAPER forbids broker_market_data")
        if "broker_execution" in cfg:
            errors.append("FILE_PAPER forbids broker_execution")

    if profile is RunProfile.STREAM_PAPER:
        if (
            "kind" in data_source
            and data_source["kind"] != "BROKER_STREAM"
        ):
            errors.append(
                "STREAM_PAPER requires data_source.kind == BROKER_STREAM"
            )
        if "kind" in execution and execution["kind"] != "PAPER":
            errors.append("STREAM_PAPER requires execution.kind == PAPER")
        if "kind" in capital and capital["kind"] != "DUMMY":
            errors.append("STREAM_PAPER requires capital.kind == DUMMY")
        if "dummy_capital" not in capital:
            errors.append("STREAM_PAPER requires capital.dummy_capital")
        if "broker_market_data" not in cfg:
            errors.append("STREAM_PAPER requires broker_market_data")
        if "filepath" in data_source:
            errors.append("STREAM_PAPER forbids data_source.filepath")
        if "broker_execution" in cfg:
            errors.append("STREAM_PAPER forbids broker_execution")

    if profile is RunProfile.STREAM_LIVE:
        if (
            "kind" in data_source
            and data_source["kind"] != "BROKER_STREAM"
        ):
            errors.append(
                "STREAM_LIVE requires data_source.kind == BROKER_STREAM"
            )
        if "kind" in execution and execution["kind"] != "BROKER":
            errors.append("STREAM_LIVE requires execution.kind == BROKER")
        if "kind" in capital and capital["kind"] != "BROKER":
            errors.append("STREAM_LIVE requires capital.kind == BROKER")
        if "broker_market_data" not in cfg:
            errors.append("STREAM_LIVE requires broker_market_data")
        if "broker_execution" not in cfg:
            errors.append("STREAM_LIVE requires broker_execution")
        if "filepath" in data_source:
            errors.append("STREAM_LIVE forbids data_source.filepath")
        if "dummy_capital" in capital:
            errors.append("STREAM_LIVE forbids capital.dummy_capital")
        if "paper_ledger" in cfg:
            errors.append("STREAM_LIVE forbids paper_ledger")

    return errors

def validate_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """
    Minimal validator: checks required top-level sections and logging presence.
    Returns {'valid': bool, 'errors': [...]}.
    GUI should run full validation before freeze.
    """
    if not isinstance(cfg, dict):
        return {
            "valid": False,
            "errors": ["Configuration must be a dictionary"],
        }

    errors = _validate_run_profile(cfg)
    errors.extend(trading_scope_errors(cfg))
    zones = cfg.get("risk", {}).get("zone_sizing") if isinstance(cfg.get("risk"), dict) else None
    if "file_policy" in cfg:
        # A named policy must survive the same validation after JSON round trips.
        # Never silently combine an incomplete preset with research-runner flags.
        if (cfg.get("run_profile") != "FILE_PAPER" or not isinstance(cfg["file_policy"], dict)
                or calculate_config_hash(cfg["file_policy"]) != calculate_config_hash(F38_B_POLICY)):
            errors.append("Expected the complete F38-B policy for FILE_PAPER")
        if any(str(key).startswith("gate_") for key in cfg):
            errors.append("F38-B cannot be mixed with research gates")
        if (cfg.get("file_apple_protection") is not True or not isinstance(zones, dict)
                or zones.get("enabled") is not True):
            errors.append("F38-B requires APPLE 1D + 2C and three-zone sizing")
        amount = cfg["capital"].get("dummy_capital") if isinstance(cfg.get("capital"), dict) else None
        if type(amount) not in (int, float) or not math.isfinite(amount) or amount <= 0:
            errors.append("F38-B requires positive finite dummy capital")
    if zones is not None:
        if not isinstance(zones, dict) or type(zones.get("enabled")) is not bool:
            errors.append("zone_sizing.enabled must be boolean")
        else:
            for key in ("special_reserve", "live_ordinary_capital", "reserve_points",
                        "zone_c_fraction", "apple_efficiency_min", "apple_window_seconds", "apple_move_atr_max"):
                v = zones.get(key)
                if (type(v) not in (int, float) or not math.isfinite(v) or v < 0
                        or key in ("zone_c_fraction", "apple_efficiency_min") and not 0 < v <= 1
                        or key in ("apple_window_seconds", "apple_move_atr_max", "reserve_points") and v == 0):
                    errors.append(f"Invalid zone_sizing.{key}")
            seen = {cfg.get("empirical_entry_permission", {}).get("apple_observation", {}).get("apple_target")}
            if "file_policy" in cfg:
                # F38-B owns PARENT allocation. A static override could bypass a reserve hold.
                seen.add(F38_B_POLICY["parent_rule"])
            for key in ("priority_rules", "reduced_rules"):
                rows = zones.get(key)
                if (not isinstance(rows, (tuple, list)) or any(not isinstance(r, str) or not r for r in rows)
                        or len(set(rows)) != len(rows) or seen.intersection(rows)):
                    errors.append(f"Invalid or overlapping zone_sizing.{key}")
                else:
                    seen.update(rows)
            study = zones.get("f32_observation", {"enabled": False})
            if not isinstance(study, dict) or type(study.get("enabled")) is not bool:
                errors.append("zone_sizing.f32_observation.enabled must be boolean")
            elif study["enabled"] or "file_policy" in cfg:
                # Reporting is optional. The recovery windows are part of F38-B.
                if cfg.get("run_profile") not in ("FILE_PAPER", "STREAM_PAPER"):
                    errors.append("F3.2 observations require a paper profile")
                offsets = study.get("offsets")
                if (not isinstance(offsets, (list, tuple)) or not offsets
                        or any(type(v) is not int or v <= 0 for v in offsets)
                        or len(set(offsets)) != len(offsets)
                        or any(type(study.get(k)) is not int or study[k] <= 0 for k in
                               ("period", "minimum_hits", "max_gap", "changes", "min_up", "weak_veto_count"))
                        or study["minimum_hits"] > len(offsets) or study["min_up"] > study["changes"]
                        or max(offsets) + study["period"] > 180):
                    errors.append("Invalid F3.2 observation windows")
                if (any(type(study.get(k)) not in (int, float) or not math.isfinite(study[k])
                        for k in ("efficiency_below", "min_atr_ratio", "weak_drift_max"))
                        or not 0 < study["efficiency_below"] <= 1 or study["min_atr_ratio"] <= 0
                        or not -1 <= study["weak_drift_max"] <= 1):
                    errors.append("Invalid F3.2 observation thresholds")
                candidates = study.get("priority_candidates")
                if (not isinstance(candidates, (list, tuple)) or not candidates
                        or any(not isinstance(v, str) or not v for v in candidates)):
                    errors.append("Invalid F3.2 priority candidates")
            if zones["enabled"]:
                if cfg.get("run_profile") == "STREAM_LIVE" and zones.get("special_reserve") and not zones.get("live_ordinary_capital"):
                    errors.append("Zone reserve requires live_ordinary_capital for STREAM_LIVE")
                if "gate_b32_case" in cfg or "gate_c13" in cfg:
                    errors.append("Disable zone sizing for historical gate comparisons")
                if cfg["empirical_entry_permission"]["entry_rules_mode"] != "CLASSIFY_ONLY":
                    errors.append("Zone sizing requires CLASSIFY_ONLY entry rules")
    if "gate_c21" in cfg:
        sizing = cfg.get("gate_c13")
        policy = cfg["gate_c21"]
        if (cfg.get("run_profile") != "FILE_PAPER" or not isinstance(sizing, dict)
                or policy not in ("R1", "R2", "R3", "R4") or sizing.get("policy") != policy
                or sizing.get("reserve_points") != 1
                or (policy == "R4" and sizing.get("side") != "CE")):
            errors.append("Gate C2.1 requires FILE_PAPER, a one-point reserve and a valid policy (R4 CE only)")
    if "gate_c13" in cfg:
        sizing = cfg["gate_c13"]
        if cfg.get("run_profile") != "FILE_PAPER" or "gate_b33" in cfg:
            errors.append("Gate C1.3 requires standalone FILE_PAPER sizing")
        if (not isinstance(sizing, dict) or sizing.get("side") not in ("CE", "PE")
                or type(sizing.get("reserve_points")) not in (int, float)
                or sizing["reserve_points"] not in (0, 0.5, 1)):
            errors.append("Gate C1.3 requires CE or PE and a 0, 0.5 or 1 point reserve")
    if "gate_b33" in cfg:
        study = cfg["gate_b33"]
        if cfg.get("run_profile") != "FILE_PAPER":
            errors.append("Gate B3.3 is restricted to FILE_PAPER")
        pe_only = isinstance(study, dict) and study.get("study_id") == "B3.5A"
        sides = ("PE",) if pe_only else ("CE", "PE")
        policies = (("R0", "conditional", "first_r0", "conditional_075") if pe_only
                    else ("R0", "R1", "conditional"))
        if (not isinstance(study, dict) or study.get("side") not in sides
                or study.get("policy") not in policies):
            errors.append("Gate B3.5A requires PE and a known TP1 policy" if pe_only
                          else "Gate B3.3 requires CE or PE and a known TP1 policy")
        else:
            for key in ("ce_after_seconds", "pe_dip_points", "fast_tp2_seconds"):
                value = study.get(key)
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    errors.append(f"gate_b33.{key} must be finite and positive")
    required_sections = [
        'strategy',
        'risk',
        'capital',
        'instrument',
        'session',
        'logging',
        'runtime',
        'feed_health',
    ]
    for s in required_sections:
        if s not in cfg:
            errors.append(f"Missing section: {s}")

    session = cfg.get("session")
    if not isinstance(session, dict):
        errors.append("session must be a dictionary")
    else:
        timezone_name = session.get("timezone")
        if not isinstance(timezone_name, str) or not timezone_name.strip():
            errors.append("session.timezone must be a non-empty timezone name")
        else:
            try:
                pytz.timezone(timezone_name.strip())
            except pytz.UnknownTimeZoneError:
                errors.append(
                    f"session.timezone is invalid: {timezone_name!r}"
                )

    errors.extend(contract_snapshot_errors(cfg))

    try:
        feed_health = cfg["feed_health"]
        if not isinstance(feed_health, dict):
            errors.append("feed_health must be a dictionary")
        else:
            required_feed_health_keys = (
                "min_consecutive_healthy_ticks_before_entry",
                "max_price_staleness_sec_entry",
                "max_price_staleness_sec_monitor",
                "live_bid_max_age_sec",
                "max_clock_delta_sec",
                "max_price_jump_fraction",
                "max_contract_snapshot_age_sec",
                "require_monotonic_exchange_timestamp",
                "open_position_untrusted_price_critical_sec",
                "margin_refresh_interval_sec",
                "max_margin_staleness_sec",
                "reconciliation_interval_sec",
                "max_reconciliation_staleness_sec",
            )

            for key in required_feed_health_keys:
                if key not in feed_health:
                    errors.append(f"feed_health.{key} is required")

            if all(key in feed_health for key in required_feed_health_keys):
                try:
                    required_ticks_raw = feed_health[
                        "min_consecutive_healthy_ticks_before_entry"
                    ]
                    if (
                        not isinstance(required_ticks_raw, int)
                        or isinstance(required_ticks_raw, bool)
                    ):
                        raise TypeError
                    required_ticks = required_ticks_raw
                    entry_staleness = float(
                        feed_health["max_price_staleness_sec_entry"]
                    )
                    monitor_staleness = float(
                        feed_health["max_price_staleness_sec_monitor"]
                    )
                    if isinstance(feed_health["live_bid_max_age_sec"], bool):
                        raise TypeError
                    live_bid_age = float(feed_health["live_bid_max_age_sec"])
                    clock_delta = float(
                        feed_health["max_clock_delta_sec"]
                    )
                    price_jump = float(
                        feed_health["max_price_jump_fraction"]
                    )
                    contract_snapshot_age = float(
                        feed_health["max_contract_snapshot_age_sec"]
                    )
                    critical_seconds = float(
                        feed_health[
                            "open_position_untrusted_price_critical_sec"
                        ]
                    )
                    margin_refresh = float(
                        feed_health["margin_refresh_interval_sec"]
                    )
                    margin_staleness = float(
                        feed_health["max_margin_staleness_sec"]
                    )
                    reconciliation_interval = float(
                        feed_health["reconciliation_interval_sec"]
                    )
                    reconciliation_staleness = float(
                        feed_health["max_reconciliation_staleness_sec"]
                    )
                except (TypeError, ValueError):
                    errors.append(
                        "feed_health numeric values must be valid numbers"
                    )
                else:
                    numeric_values = (
                        entry_staleness,
                        monitor_staleness,
                        live_bid_age,
                        clock_delta,
                        price_jump,
                        contract_snapshot_age,
                        critical_seconds,
                        margin_refresh,
                        margin_staleness,
                        reconciliation_interval,
                        reconciliation_staleness,
                    )
                    if not all(
                        math.isfinite(value)
                        for value in numeric_values
                    ):
                        errors.append(
                            "feed_health numeric values must be finite"
                        )
                    if required_ticks < MIN_ENTRY_HEALTHY_TICKS:
                        errors.append(
                            "feed_health.min_consecutive_healthy_ticks_before_entry "
                            f"must be >= {MIN_ENTRY_HEALTHY_TICKS}"
                        )
                    if entry_staleness <= 0.0:
                        errors.append(
                            "feed_health.max_price_staleness_sec_entry must be > 0"
                        )
                    if monitor_staleness <= entry_staleness:
                        errors.append(
                            "feed-health monitor staleness must be greater than entry staleness"
                        )
                    if live_bid_age <= 0.0:
                        errors.append("feed_health.live_bid_max_age_sec must be > 0")
                    if clock_delta <= 0.0:
                        errors.append(
                            "feed_health.max_clock_delta_sec must be > 0"
                        )
                    if price_jump <= 0.0:
                        errors.append(
                            "feed_health.max_price_jump_fraction must be > 0"
                        )
                    if contract_snapshot_age <= 0.0:
                        errors.append(
                            "feed_health.max_contract_snapshot_age_sec must be > 0"
                        )
                    if margin_refresh <= 0.0:
                        errors.append(
                            "feed_health.margin_refresh_interval_sec must be > 0"
                        )
                    if margin_staleness <= margin_refresh:
                        errors.append(
                            "feed_health.max_margin_staleness_sec must be greater than margin refresh interval"
                        )
                    if reconciliation_interval <= 0.0:
                        errors.append(
                            "feed_health.reconciliation_interval_sec must be > 0"
                        )
                    if reconciliation_staleness <= reconciliation_interval:
                        errors.append(
                            "feed_health.max_reconciliation_staleness_sec must be greater than reconciliation interval"
                        )
                    if critical_seconds <= 0.0:
                        errors.append(
                            "feed_health.open_position_untrusted_price_critical_sec must be > 0"
                        )
                if not isinstance(
                    feed_health[
                        "require_monotonic_exchange_timestamp"
                    ],
                    bool,
                ):
                    errors.append(
                        "feed_health.require_monotonic_exchange_timestamp must be boolean"
                    )
    except KeyError:
        pass

    try:
        runtime = cfg["runtime"]
        if not isinstance(runtime, dict):
            errors.append("runtime must be a dictionary")
        elif "engine_clock_interval_seconds" not in runtime:
            errors.append(
                "runtime.engine_clock_interval_seconds is required"
            )
        else:
            interval = float(runtime["engine_clock_interval_seconds"])
            if not math.isfinite(interval) or interval <= 0.0:
                errors.append(
                    "runtime.engine_clock_interval_seconds must be > 0"
                )
    except (KeyError, TypeError, ValueError):
        errors.append("Invalid runtime.engine_clock_interval_seconds")

    if 'session' in cfg:
        try:
            warmup_minutes = float(cfg['session'].get('startup_warmup_minutes', 3.5))
            if warmup_minutes <= 0 or warmup_minutes > 120:
                errors.append("startup_warmup_minutes: Must be between 0.1 and 120 minutes")
        except (ValueError, TypeError):
            errors.append("startup_warmup_minutes: Must be a valid number")

    # logging: enforce canonical key 'logfile'
    try:
        log = cfg['logging']
        if 'logfile' not in log or not log['logfile']:
            errors.append("logging.logfile is required")
    except Exception:
        errors.append("Invalid logging section")

    # Validate instrument mapping consistency
    instrument_errors = validate_instrument_consistency(cfg)
    errors.extend(instrument_errors.get('errors', []))

    # Paper profiles use one capital input named dummy_capital. Live capital is
    # broker-derived and therefore has no user-entered capital value.
    try:
        capital_cfg = cfg.get("capital", {})
        if capital_cfg.get("kind") == "DUMMY":
            dummy_capital = float(capital_cfg["dummy_capital"])
            if dummy_capital <= 0.0:
                errors.append(
                    "capital.dummy_capital must be greater than 0"
                )
    except Exception:
        errors.append("Invalid capital.dummy_capital")

    try:
        per_trade_percent = cfg["risk"]["risk_per_trade_percent"]
        if isinstance(per_trade_percent, bool) or not 0.0 <= float(per_trade_percent) <= 100.0:
            errors.append(
                "risk.risk_per_trade_percent must be between 0 and 100 "
                "(0 disables the per-trade sizing cap)"
            )
    except (KeyError, TypeError, ValueError):
        errors.append("Invalid risk.risk_per_trade_percent")


    try:
        daily_percent = cfg['risk']['daily_loss_limit_percent']
        if isinstance(daily_percent, bool) or not math.isfinite(float(daily_percent)) or not 0 < float(daily_percent) <= 100:
            errors.append("risk.daily_loss_limit_percent must be greater than 0 and no more than 100")
    except (KeyError, TypeError, ValueError):
        errors.append("risk.daily_loss_limit_percent must be a finite positive percentage")

    from myQuant.core.transaction_costs import decimal_rates

    try:
        decimal_rates(cfg['risk'])
    except (KeyError, ValueError) as exc:
        errors.append(str(exc))

    from myQuant.live.bsl_protection import BslPolicy

    try:
        BslPolicy.from_risk(cfg['risk'])
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"Invalid risk BSL arming policy: {exc}")

    # Session Loss Limit validation
    if cfg.get('risk', {}).get('session_loss_limit_enabled'):
            try:
                limit = float(cfg.get('risk', {}).get('session_loss_limit', 500.0))
                if limit < 0:
                    errors.append("session_loss_limit must be non-negative.")
            except (ValueError, TypeError):
                errors.append("session_loss_limit must be a valid number.")

    # Trade Time Limit validation
    try:
        risk_cfg = cfg['risk']
        ttl_enabled = risk_cfg['trade_time_limit_enabled']
        if ttl_enabled:
            ttl_minutes = risk_cfg['trade_time_limit_minutes']
            ttl_min = float(risk_cfg['trade_time_limit_min_minutes'])
            ttl_max = float(risk_cfg['trade_time_limit_max_minutes'])
            
            # Type check
            if not isinstance(ttl_minutes, (int, float)):
                errors.append(
                    f"trade_time_limit_minutes must be numeric, "
                    f"got {type(ttl_minutes).__name__}: {ttl_minutes}"
                )
            else:
                # Range check against SSOT bounds from defaults.py
                ttl_minutes = float(ttl_minutes)
                if ttl_minutes < ttl_min or ttl_minutes > ttl_max:
                    errors.append(
                        f"trade_time_limit_minutes must be {ttl_min:g}-{ttl_max:g} "
                        f"(SSOT range), got {ttl_minutes}"
                    )
    except Exception as e:
        errors.append(f"Error validating trade_time_limit: {str(e)}")

    # Price-Above-Exit (PAE) release-condition validation
    try:
        risk_cfg = cfg.get('risk', {})
        pae_enabled = bool(risk_cfg.get('price_above_exit_filter_enabled', False))

        use_price_condition = risk_cfg.get('price_above_exit_use_price_condition', True)
        use_time_condition = risk_cfg.get('price_above_exit_use_time_condition', True)
        release_mode = str(risk_cfg.get('price_above_exit_release_mode', 'any')).strip().lower()

        if not isinstance(use_price_condition, bool):
            errors.append(
                f"price_above_exit_use_price_condition must be bool, got "
                f"{type(use_price_condition).__name__}: {use_price_condition}"
            )

        if not isinstance(use_time_condition, bool):
            errors.append(
                f"price_above_exit_use_time_condition must be bool, got "
                f"{type(use_time_condition).__name__}: {use_time_condition}"
            )

        if release_mode not in {'any', 'all'}:
            errors.append(
                f"price_above_exit_release_mode must be 'any' or 'all', got {release_mode}"
            )

        if pae_enabled:
            if not bool(use_price_condition) and not bool(use_time_condition):
                errors.append(
                    "price_above_exit_filter_enabled requires at least one active release condition "
                    "(price_above_exit_use_price_condition or price_above_exit_use_time_condition)"
                )

            # Existing core PAE numeric fields should remain valid when relevant
            if bool(use_price_condition):
                price_buffer_points = risk_cfg.get('price_buffer_points', 0.0)
                if not isinstance(price_buffer_points, (int, float)):
                    errors.append(
                        f"price_buffer_points must be numeric, got "
                        f"{type(price_buffer_points).__name__}: {price_buffer_points}"
                    )
                else:
                    price_buffer_points = float(price_buffer_points)
                    if price_buffer_points < 0:
                        errors.append(
                            f"price_buffer_points must be non-negative, got {price_buffer_points}"
                        )

            if bool(use_time_condition):
                filter_duration_seconds = risk_cfg.get('filter_duration_seconds', 180)
                if not isinstance(filter_duration_seconds, (int, float)):
                    errors.append(
                        f"filter_duration_seconds must be numeric, got "
                        f"{type(filter_duration_seconds).__name__}: {filter_duration_seconds}"
                    )
                else:
                    filter_duration_seconds = float(filter_duration_seconds)
                    if filter_duration_seconds < 0:
                        errors.append(
                            f"filter_duration_seconds must be non-negative, got {filter_duration_seconds}"
                        )
    except Exception as e:
        errors.append(f"Error validating price_above_exit configuration: {str(e)}")

    # ------------------------------------------------------------------
    # Modular trigger pattern validation (BSL / PAE / Re-entry)
    # ------------------------------------------------------------------
    try:
        risk_cfg = cfg.get('risk', {})
        pattern_families = risk_cfg.get('trigger_pattern_families', {})
        bsl_patterns = risk_cfg.get('bsl_trigger_patterns', [])
        pae_patterns = risk_cfg.get('pae_trigger_patterns', [])
        reentry_patterns = risk_cfg.get('reentry_trigger_patterns', [])

        if not isinstance(pattern_families, dict):
            errors.append("risk.trigger_pattern_families must be a dict")
            pattern_families = {}

        allowed_pattern_types = {'count_in_window'}
        allowed_anchor_modes = {'max_exit_price', 'last_exit_price'}
        allowed_outcomes = {
            'CTS1-S', 'CTS1-H', 'CTS2-S', 'CTS2-H', 'CTS1', 'CTS2', 'CTSL', 'CTSL1', 'CTSL2',
            'BSL', 'TSL', 'TP1', 'TP2', 'TP3', 'TL', 'TR',
            'MEX', 'SESSION_END', 'STRATEGY_EXIT', 'OTHER'
        }

        if not isinstance(bsl_patterns, list):
            errors.append("risk.bsl_trigger_patterns must be a list")
        if not isinstance(pae_patterns, list):
            errors.append("risk.pae_trigger_patterns must be a list")
        if not isinstance(reentry_patterns, list):
            errors.append("risk.reentry_trigger_patterns must be a list")

        def _validate_pattern_list(patterns, module_name):
            if not isinstance(patterns, list):
                errors.append(f"risk.{module_name}_trigger_patterns must be a list")
                return

            for idx, pattern in enumerate(patterns):
                prefix = f"risk.{module_name}_trigger_patterns[{idx}]"

                if not isinstance(pattern, dict):
                    errors.append(f"{prefix} must be a dict")
                    continue

                enabled = pattern.get('enabled', True)
                if not isinstance(enabled, bool):
                    errors.append(f"{prefix}.enabled must be bool")

                label = pattern.get('label')
                if not isinstance(label, str) or not label.strip():
                    errors.append(f"{prefix}.label must be a non-empty string")

                pattern_type = str(pattern.get('pattern_type', '')).strip().lower()
                if pattern_type not in allowed_pattern_types:
                    errors.append(
                        f"{prefix}.pattern_type must be one of {sorted(allowed_pattern_types)}, got {pattern_type}"
                    )

                lookback = pattern.get('lookback')
                threshold = pattern.get('threshold')
                if not isinstance(lookback, int) or lookback <= 0:
                    errors.append(f"{prefix}.lookback must be a positive int")
                if not isinstance(threshold, int) or threshold <= 0:
                    errors.append(f"{prefix}.threshold must be a positive int")
                if isinstance(lookback, int) and isinstance(threshold, int) and threshold > lookback:
                    errors.append(f"{prefix}.threshold must be <= lookback")

                family = pattern.get('family')
                outcomes = pattern.get('outcomes')

                if family is not None:
                    if not isinstance(family, str) or family not in pattern_families:
                        errors.append(f"{prefix}.family must reference a valid trigger_pattern_families key")
                    else:
                        family_outcomes = pattern_families.get(family, [])
                        if not isinstance(family_outcomes, list) or not family_outcomes:
                            errors.append(f"{prefix}.family references an empty or invalid family")
                        else:
                            for outcome in family_outcomes:
                                if outcome not in allowed_outcomes:
                                    errors.append(
                                        f"{prefix}.family contains invalid outcome '{outcome}'"
                                    )
                else:
                    if not isinstance(outcomes, list) or not outcomes:
                        errors.append(f"{prefix}.outcomes must be a non-empty list when family is omitted")
                    else:
                        for outcome in outcomes:
                            if not isinstance(outcome, str) or outcome.upper() not in allowed_outcomes:
                                errors.append(f"{prefix}.outcomes contains invalid value '{outcome}'")

                priority = pattern.get('priority', 100)
                if not isinstance(priority, int):
                    errors.append(f"{prefix}.priority must be int")

                if module_name == 'bsl':
                    level = pattern.get('level')
                    if level not in (1, 2):
                        errors.append(f"{prefix}.level must be 1 or 2")

                if module_name == 'reentry':
                    level = pattern.get('level')
                    if level not in (1, 2, 3):
                        errors.append(f"{prefix}.level must be 1, 2, or 3")

                if module_name == 'pae':
                    anchor_mode = pattern.get('anchor_mode', 'max_exit_price')
                    if anchor_mode not in allowed_anchor_modes:
                        errors.append(
                            f"{prefix}.anchor_mode must be one of {sorted(allowed_anchor_modes)}, got {anchor_mode}"
                        )

        _validate_pattern_list(bsl_patterns, 'bsl')
        _validate_pattern_list(pae_patterns, 'pae')
        _validate_pattern_list(reentry_patterns, 'reentry')

    except Exception as e:
        errors.append(f"Error validating modular trigger patterns: {str(e)}")

    # ------------------------------------------------------------------
    # Phase 1 authoritative EntryPermissionEngine validation
    # ------------------------------------------------------------------
    try:
        entry_filter = cfg.get('entry_filter', {})
        if entry_filter:
            if not isinstance(entry_filter, dict):
                errors.append("entry_filter must be a dict")
            else:
                # Layer 1
                l1 = entry_filter.get('layer1_session_regime', {})
                if l1:
                    if not isinstance(l1, dict):
                        errors.append("entry_filter.layer1_session_regime must be a dict")
                    else:
                        for key in ('negative_drift_scalar', 'uncertain_scalar', 'strong_directional_scalar', 'mixed_scalar'):
                            if key in l1:
                                try:
                                    val = float(l1[key])
                                    if val < 0 or val > 2:
                                        errors.append(f"entry_filter.layer1_session_regime.{key} must be between 0 and 2")
                                except Exception:
                                    errors.append(f"entry_filter.layer1_session_regime.{key} must be numeric")

                # Layer 4
                l4 = entry_filter.get('layer4_momentum_gate', {})
                if l4:
                    try:
                        band = l4.get('danger_band', [0.5, 1.0])
                        if not isinstance(band, (list, tuple)) or len(band) != 2:
                            errors.append("entry_filter.layer4_momentum_gate.danger_band must be a 2-item list")
                        else:
                            lo = float(band[0]); hi = float(band[1])
                            if not (0 <= lo < hi <= 3):
                                errors.append("entry_filter.layer4_momentum_gate.danger_band must satisfy 0 <= low < high <= 3")
                    except Exception:
                        errors.append("entry_filter.layer4_momentum_gate.danger_band must be numeric")

                # Layer 5
                l5 = entry_filter.get('layer5_state_machine', {})
                if l5:
                    if not isinstance(l5, dict):
                        errors.append("entry_filter.layer5_state_machine must be a dict")
                    else:
                        state_scalars = l5.get('state_scalars', {})
                        if state_scalars and not isinstance(state_scalars, dict):
                            errors.append("entry_filter.layer5_state_machine.state_scalars must be a dict")
                        else:
                            for state_name, scalar in (state_scalars or {}).items():
                                try:
                                    sval = float(scalar)
                                    if sval < 0 or sval > 2:
                                        errors.append(f"entry_filter.layer5_state_machine.state_scalars.{state_name} must be between 0 and 2")
                                except Exception:
                                    errors.append(f"entry_filter.layer5_state_machine.state_scalars.{state_name} must be numeric")

                        state_gate_modes = l5.get('state_gate_modes', {})
                        if state_gate_modes and not isinstance(state_gate_modes, dict):
                            errors.append("entry_filter.layer5_state_machine.state_gate_modes must be a dict")
                        else:
                            allowed_gate_names = {
                                'ema_positive',
                                'ema_streak_min',
                                'reclaim_ok',
                                'quality_min',
                                'cooldown_cleared',
                            }
                            for state_name, gates in (state_gate_modes or {}).items():
                                if not isinstance(gates, list):
                                    errors.append(f"entry_filter.layer5_state_machine.state_gate_modes.{state_name} must be a list")
                                    continue
                                for gate_name in gates:
                                    if gate_name not in allowed_gate_names:
                                        errors.append(
                                            f"entry_filter.layer5_state_machine.state_gate_modes.{state_name} "
                                            f"contains invalid gate '{gate_name}'"
                                        )

                        state_quality_thresholds = l5.get('state_quality_thresholds', {})
                        if state_quality_thresholds and not isinstance(state_quality_thresholds, dict):
                            errors.append("entry_filter.layer5_state_machine.state_quality_thresholds must be a dict")
                        else:
                            for state_name, val in (state_quality_thresholds or {}).items():
                                try:
                                    fval = float(val)
                                    if fval < 0 or fval > 100:
                                        errors.append(
                                            f"entry_filter.layer5_state_machine.state_quality_thresholds.{state_name} "
                                            f"must be between 0 and 100"
                                        )
                                except Exception:
                                    errors.append(
                                        f"entry_filter.layer5_state_machine.state_quality_thresholds.{state_name} "
                                        f"must be numeric"
                                    )

                        state_ema_streak_thresholds = l5.get('state_ema_streak_thresholds', {})
                        if state_ema_streak_thresholds and not isinstance(state_ema_streak_thresholds, dict):
                            errors.append("entry_filter.layer5_state_machine.state_ema_streak_thresholds must be a dict")
                        else:
                            for state_name, val in (state_ema_streak_thresholds or {}).items():
                                try:
                                    ival = int(val)
                                    if ival < 0 or ival > 100:
                                        errors.append(
                                            f"entry_filter.layer5_state_machine.state_ema_streak_thresholds.{state_name} "
                                            f"must be between 0 and 100"
                                        )
                                except Exception:
                                    errors.append(
                                        f"entry_filter.layer5_state_machine.state_ema_streak_thresholds.{state_name} "
                                        f"must be int-like"
                                    )

                        market_unlock = l5.get('market_unlock', {})
                        if market_unlock:
                            if not isinstance(market_unlock, dict):
                                errors.append("entry_filter.layer5_state_machine.market_unlock must be a dict")
                            else:
                                mode = str(market_unlock.get('mode', 'soften')).strip().lower()
                                if mode not in {'soften', 'release'}:
                                    errors.append("entry_filter.layer5_state_machine.market_unlock.mode must be 'soften' or 'release'")

                                target = str(market_unlock.get('release_target_state', 'FRAGILE')).strip().upper()
                                if target not in {'FRAGILE', 'HEALTHY'}:
                                    errors.append(
                                        "entry_filter.layer5_state_machine.market_unlock.release_target_state "
                                        "must be FRAGILE or HEALTHY"
                                    )

                                for bool_key in (
                                    'enabled',
                                    'require_cooldown_cleared',
                                    'require_ema_positive',
                                    'require_reclaim_ok',
                                ):
                                    if bool_key in market_unlock and not isinstance(market_unlock[bool_key], bool):
                                        errors.append(
                                            f"entry_filter.layer5_state_machine.market_unlock.{bool_key} must be bool"
                                        )

                                try:
                                    streak_min = int(market_unlock.get('require_ema_streak_min', 5))
                                    if streak_min < 0 or streak_min > 100:
                                        errors.append(
                                            "entry_filter.layer5_state_machine.market_unlock.require_ema_streak_min "
                                            "must be between 0 and 100"
                                        )
                                except Exception:
                                    errors.append(
                                        "entry_filter.layer5_state_machine.market_unlock.require_ema_streak_min must be int-like"
                                    )

                                try:
                                    quality_min = float(market_unlock.get('require_quality_min', 60.0))
                                    if quality_min < 0 or quality_min > 100:
                                        errors.append(
                                            "entry_filter.layer5_state_machine.market_unlock.require_quality_min "
                                            "must be between 0 and 100"
                                        )
                                except Exception:
                                    errors.append(
                                        "entry_filter.layer5_state_machine.market_unlock.require_quality_min must be numeric"
                                    )

                        cts1h_precursor_control = l5.get('cts1h_precursor_control', {})
                        if cts1h_precursor_control:
                            if not isinstance(cts1h_precursor_control, dict):
                                errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control must be a dict")
                            else:
                                if 'enabled' in cts1h_precursor_control and not isinstance(cts1h_precursor_control.get('enabled'), bool):
                                    errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.enabled must be bool")

                                one_shot = cts1h_precursor_control.get('one_shot', {})
                                if one_shot:
                                    if not isinstance(one_shot, dict):
                                        errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.one_shot must be a dict")
                                    else:
                                        if 'consume_on_evaluate' in one_shot and not isinstance(one_shot.get('consume_on_evaluate'), bool):
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.one_shot.consume_on_evaluate must be bool"
                                            )
                                        rules = one_shot.get('rules', [])
                                        if not isinstance(rules, list):
                                            errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.one_shot.rules must be a list")
                                        else:
                                            allowed_actions = {'reduce_size', 'block'}
                                            allowed_outcomes = {
                                                'CTS1', 'CTS2', 'CTS1-S', 'CTS1-H', 'CTS2-S', 'CTS2-H',
                                                'BSL', 'TP1', 'TP2', 'TP3', 'TSL', 'TL', 'MEX',
                                                'SESSION_END', 'STRATEGY_EXIT', 'OTHER'
                                            }
                                            for idx, rule in enumerate(rules):
                                                prefix = f"entry_filter.layer5_state_machine.cts1h_precursor_control.one_shot.rules[{idx}]"
                                                if not isinstance(rule, dict):
                                                    errors.append(f"{prefix} must be a dict")
                                                    continue
                                                label = rule.get('label')
                                                if not isinstance(label, str) or not label.strip():
                                                    errors.append(f"{prefix}.label must be a non-empty string")
                                                pattern = rule.get('pattern', [])
                                                if not isinstance(pattern, list) or not pattern:
                                                    errors.append(f"{prefix}.pattern must be a non-empty list")
                                                else:
                                                    for outcome in pattern:
                                                        if not isinstance(outcome, str) or outcome.upper() not in allowed_outcomes:
                                                            errors.append(f"{prefix}.pattern contains invalid outcome '{outcome}'")
                                                action = str(rule.get('action', '')).strip().lower()
                                                if action not in allowed_actions:
                                                    errors.append(f"{prefix}.action must be one of {sorted(allowed_actions)}")
                                                try:
                                                    size_scalar = float(rule.get('size_scalar', 1.0))
                                                    if size_scalar < 0.0 or size_scalar > 1.0:
                                                        errors.append(f"{prefix}.size_scalar must be between 0.0 and 1.0")
                                                except Exception:
                                                    errors.append(f"{prefix}.size_scalar must be numeric")
                                                if 'apply_time_bucket_modifier' in rule and not isinstance(rule.get('apply_time_bucket_modifier'), bool):
                                                    errors.append(f"{prefix}.apply_time_bucket_modifier must be bool")
                                                if 'enabled' in rule and not isinstance(rule.get('enabled'), bool):
                                                    errors.append(f"{prefix}.enabled must be bool")

                                persistent = cts1h_precursor_control.get('persistent', {})
                                if persistent:
                                    if not isinstance(persistent, dict):
                                        errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.persistent must be a dict")
                                    else:
                                        for int_key in ('lookback', 'watch_min_score', 'fragile_min_score', 'locked_min_score', 'hard_damage_lock_count'):
                                            try:
                                                ival = int(persistent.get(int_key, 0))
                                                if ival < 0:
                                                    errors.append(
                                                        f"entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.{int_key} must be >= 0"
                                                    )
                                            except Exception:
                                                errors.append(
                                                    f"entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.{int_key} must be int-like"
                                                )
                                        outcome_weights = persistent.get('outcome_weights', {})
                                        if not isinstance(outcome_weights, dict) or not outcome_weights:
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.outcome_weights must be a non-empty dict"
                                            )
                                        else:
                                            for outcome, weight in outcome_weights.items():
                                                try:
                                                    float(weight)
                                                except Exception:
                                                    errors.append(
                                                        f"entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.outcome_weights.{outcome} must be numeric"
                                                    )
                                        hard_damage_outcomes = persistent.get('hard_damage_outcomes', [])
                                        if not isinstance(hard_damage_outcomes, list) or not hard_damage_outcomes:
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.hard_damage_outcomes must be a non-empty list"
                                            )
                                        else:
                                            allowed_outcomes = {
                                                'CTS1', 'CTS2', 'CTS1-S', 'CTS1-H', 'CTS2-S', 'CTS2-H',
                                                'BSL', 'TP1', 'TP2', 'TP3', 'TSL', 'TL', 'MEX',
                                                'SESSION_END', 'STRATEGY_EXIT', 'OTHER'
                                            }
                                            for outcome in hard_damage_outcomes:
                                                if not isinstance(outcome, str) or outcome.upper() not in allowed_outcomes:
                                                    errors.append(
                                                        f"entry_filter.layer5_state_machine.cts1h_precursor_control.persistent.hard_damage_outcomes contains invalid outcome '{outcome}'"
                                                    )

                                time_bucket_modifiers = cts1h_precursor_control.get('time_bucket_modifiers', {})
                                if time_bucket_modifiers:
                                    if not isinstance(time_bucket_modifiers, dict):
                                        errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.time_bucket_modifiers must be a dict")
                                    else:
                                        if 'enabled' in time_bucket_modifiers and not isinstance(time_bucket_modifiers.get('enabled'), bool):
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.time_bucket_modifiers.enabled must be bool"
                                            )
                                        buckets = time_bucket_modifiers.get('buckets', [])
                                        if not isinstance(buckets, list):
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.time_bucket_modifiers.buckets must be a list"
                                            )
                                        else:
                                            for idx, bucket in enumerate(buckets):
                                                prefix = f"entry_filter.layer5_state_machine.cts1h_precursor_control.time_bucket_modifiers.buckets[{idx}]"
                                                if not isinstance(bucket, dict):
                                                    errors.append(f"{prefix} must be a dict")
                                                    continue
                                                for key in ('start', 'end'):
                                                    val = str(bucket.get(key, '')).strip()
                                                    if not re.match(r'^\d{2}:\d{2}$', val):
                                                        errors.append(f"{prefix}.{key} must be in HH:MM format")
                                                try:
                                                    mult = float(bucket.get('scalar_multiplier', 1.0))
                                                    if mult < 0.0 or mult > 1.0:
                                                        errors.append(f"{prefix}.scalar_multiplier must be between 0.0 and 1.0")
                                                except Exception:
                                                    errors.append(f"{prefix}.scalar_multiplier must be numeric")

                                recovery = cts1h_precursor_control.get('recovery', {})
                                if recovery:
                                    if not isinstance(recovery, dict):
                                        errors.append("entry_filter.layer5_state_machine.cts1h_precursor_control.recovery must be a dict")
                                    else:
                                        if 'enabled' in recovery and not isinstance(recovery.get('enabled'), bool):
                                            errors.append(
                                                "entry_filter.layer5_state_machine.cts1h_precursor_control.recovery.enabled must be bool"
                                            )
                                        for int_key in (
                                            'watch_tp_needed',
                                            'fragile_tp_needed',
                                            'fragile_hard_drift_tp2_needed',
                                            'fragile_hard_drift_tp_needed',
                                        ):
                                            try:
                                                ival = int(recovery.get(int_key, 0))
                                                if ival < 0:
                                                    errors.append(
                                                        f"entry_filter.layer5_state_machine.cts1h_precursor_control.recovery.{int_key} must be >= 0"
                                                    )
                                            except Exception:
                                                errors.append(
                                                    f"entry_filter.layer5_state_machine.cts1h_precursor_control.recovery.{int_key} must be int-like"
                                                )

                # Layer 6
                l6 = entry_filter.get('layer6_minimum_threshold', {})
                if l6:
                    try:
                        minimum_pct = float(l6.get('minimum_pct', 0.30))
                        if minimum_pct < 0 or minimum_pct > 1:
                            errors.append("entry_filter.layer6_minimum_threshold.minimum_pct must be between 0 and 1")
                    except Exception:
                        errors.append("entry_filter.layer6_minimum_threshold.minimum_pct must be numeric")
    except Exception as e:
        errors.append(f"Error validating entry_filter configuration: {str(e)}")

    # ------------------------------------------------------------------
    # Adaptive Stop Loss validation
    # ------------------------------------------------------------------
    try:
        risk_cfg = cfg.get('risk', {})
        adaptive_sl_enabled = risk_cfg.get('adaptive_stop_loss_enabled', False)
        adaptive_sl_default_points = risk_cfg.get('adaptive_stop_loss_default_points', None)
        adaptive_sl_patterns = risk_cfg.get('adaptive_stop_loss_trigger_patterns', [])
        pattern_families = risk_cfg.get('trigger_pattern_families', {})

        allowed_pattern_types = {'count_in_window'}
        allowed_outcomes = {
            'CTS1-S', 'CTS1-H', 'CTS2-S', 'CTS2-H', 'CTS1', 'CTS2', 'CTSL', 'CTSL1', 'CTSL2',
            'BSL', 'TSL', 'TP1', 'TP2', 'TP3', 'TL', 'TR',
            'MEX', 'SESSION_END', 'STRATEGY_EXIT', 'OTHER'
        }

        if not isinstance(adaptive_sl_enabled, bool):
            errors.append("risk.adaptive_stop_loss_enabled must be bool")

        if adaptive_sl_default_points is None:
            errors.append("risk.adaptive_stop_loss_default_points is required")
        elif not isinstance(adaptive_sl_default_points, (int, float)):
            errors.append("risk.adaptive_stop_loss_default_points must be numeric")
        elif float(adaptive_sl_default_points) <= 0:
            errors.append("risk.adaptive_stop_loss_default_points must be positive")

        if not isinstance(adaptive_sl_patterns, list):
            errors.append("risk.adaptive_stop_loss_trigger_patterns must be a list")
        else:
            for idx, pattern in enumerate(adaptive_sl_patterns):
                prefix = f"risk.adaptive_stop_loss_trigger_patterns[{idx}]"

                if not isinstance(pattern, dict):
                    errors.append(f"{prefix} must be a dict")
                    continue

                enabled = pattern.get('enabled', True)
                if not isinstance(enabled, bool):
                    errors.append(f"{prefix}.enabled must be bool")

                label = pattern.get('label')
                if not isinstance(label, str) or not label.strip():
                    errors.append(f"{prefix}.label must be a non-empty string")

                pattern_type = str(pattern.get('pattern_type', '')).strip().lower()
                if pattern_type not in allowed_pattern_types:
                    errors.append(
                        f"{prefix}.pattern_type must be one of {sorted(allowed_pattern_types)}, got {pattern_type}"
                    )

                lookback = pattern.get('lookback')
                threshold = pattern.get('threshold')
                if not isinstance(lookback, int) or lookback <= 0:
                    errors.append(f"{prefix}.lookback must be a positive int")
                if not isinstance(threshold, int) or threshold <= 0:
                    errors.append(f"{prefix}.threshold must be a positive int")
                if isinstance(lookback, int) and isinstance(threshold, int) and threshold > lookback:
                    errors.append(f"{prefix}.threshold must be <= lookback")

                family = pattern.get('family')
                outcomes = pattern.get('outcomes')

                if family is not None:
                    if not isinstance(family, str) or family not in pattern_families:
                        errors.append(f"{prefix}.family must reference a valid trigger_pattern_families key")
                    else:
                        family_outcomes = pattern_families.get(family, [])
                        if not isinstance(family_outcomes, list) or not family_outcomes:
                            errors.append(f"{prefix}.family references an empty or invalid family")
                        else:
                            for outcome in family_outcomes:
                                if outcome not in allowed_outcomes:
                                    errors.append(f"{prefix}.family contains invalid outcome '{outcome}'")
                else:
                    if not isinstance(outcomes, list) or not outcomes:
                        errors.append(f"{prefix}.outcomes must be a non-empty list when family is omitted")
                    else:
                        for outcome in outcomes:
                            if not isinstance(outcome, str) or outcome.upper() not in allowed_outcomes:
                                errors.append(f"{prefix}.outcomes contains invalid value '{outcome}'")

                priority = pattern.get('priority', 100)
                if not isinstance(priority, int):
                    errors.append(f"{prefix}.priority must be int")

                override_points = pattern.get('base_sl_override_points', None)
                if override_points is None:
                    errors.append(f"{prefix}.base_sl_override_points is required")
                elif not isinstance(override_points, (int, float)):
                    errors.append(f"{prefix}.base_sl_override_points must be numeric")
                elif float(override_points) <= 0:
                    errors.append(f"{prefix}.base_sl_override_points must be positive")

    except Exception as e:
        errors.append(f"Error validating adaptive stop loss configuration: {str(e)}")

    # ------------------------------------------------------------------
    # Adaptive Stop Loss (ASL) Ratchet validation
    # ------------------------------------------------------------------
    try:
        risk_cfg = cfg.get('risk', {})
        if 'asl_ratchet_enabled' in risk_cfg:
            if not isinstance(risk_cfg['asl_ratchet_enabled'], bool):
                errors.append("risk.asl_ratchet_enabled must be bool")
        if 'asl_tp1_risk_reduction_pct' in risk_cfg:
            if not isinstance(risk_cfg['asl_tp1_risk_reduction_pct'], (int, float)):
                errors.append("risk.asl_tp1_risk_reduction_pct must be numeric")
        if 'asl_tp2_breakeven_buffer' in risk_cfg:
            if not isinstance(risk_cfg['asl_tp2_breakeven_buffer'], (int, float)):
                errors.append("risk.asl_tp2_breakeven_buffer must be numeric")
    except Exception as e:
        errors.append(f"Error validating ASL ratchet config: {str(e)}")

    # ------------------------------------------------------------------
    # Active TP level validation
    # ------------------------------------------------------------------
    try:
        risk_cfg = cfg.get('risk', {})
        if 'active_tp_level' not in risk_cfg:
            errors.append("risk.active_tp_level is required")
        else:
            active_tp_level = int(risk_cfg.get('active_tp_level'))
            if active_tp_level < 1:
                errors.append(f"risk.active_tp_level must be >= 1, got {active_tp_level}")

            tp_points = risk_cfg.get('tp_points', [])
            if isinstance(tp_points, (list, tuple)) and tp_points:
                if active_tp_level > len(tp_points):
                    errors.append(
                        f"risk.active_tp_level={active_tp_level} exceeds configured TP count {len(tp_points)}"
                    )
    except Exception as e:
        errors.append(f"Error validating risk.active_tp_level: {str(e)}")

    # Cascading CTS validation
    try:
        risk_cfg = cfg.get('risk', {})
        cts_enabled = bool(risk_cfg.get('cascading_cts_enabled', False))

        tp_points = risk_cfg.get('tp_points', [])
        tp_percents = risk_cfg.get('tp_percents', [])
        cts_timers = risk_cfg.get('cts_timers_seconds', [])

        if cts_enabled:
            if not isinstance(tp_points, list) or len(tp_points) == 0:
                errors.append("cascading_cts_enabled requires at least one TP leg in risk.tp_points")

            if not isinstance(tp_percents, list):
                errors.append("risk.tp_percents must be a list when cascading_cts_enabled is True")

            if not isinstance(cts_timers, list):
                errors.append("risk.cts_timers_seconds must be a list when cascading_cts_enabled is True")
            else:
                if isinstance(tp_points, list) and len(cts_timers) != len(tp_points):
                    errors.append("cts_timers_seconds length must match tp_points length")
                if isinstance(tp_percents, list) and len(cts_timers) != len(tp_percents):
                    errors.append("cts_timers_seconds length must match tp_percents length")

                for idx, timer in enumerate(cts_timers):
                    if not isinstance(timer, (int, float)):
                        errors.append(
                            f"cts_timers_seconds[{idx}] must be numeric, got "
                            f"{type(timer).__name__}: {timer}"
                        )
                    else:
                        timer = float(timer)
                        if timer <= 0:
                            errors.append(f"cts_timers_seconds[{idx}] must be positive, got {timer}")
                        elif timer < 5 or timer > 1800:
                            errors.append(
                                f"cts_timers_seconds[{idx}] must be 5-1800 seconds, got {timer}"
                            )
    except Exception as e:
        errors.append(f"Error validating cascading CTS config: {str(e)}")

    # BSL precursor-based pre-entry position sizing validation
    try:
        risk_cfg = cfg.get('risk', {})
        if risk_cfg.get('bsl_precursor_sizing_enabled', False):
            valid_buckets = {"LOW", "MEDIUM", "HIGH"}

            for lvl in (1, 2):
                enabled = bool(risk_cfg.get(f'bsl_precursor_level{lvl}_enabled', False))
                if not enabled:
                    continue

                trig = str(risk_cfg.get(f'bsl_precursor_level{lvl}_trigger_bucket', 'MEDIUM')).upper()
                keep = float(risk_cfg.get(f'bsl_precursor_level{lvl}_keep_size_pct', 100.0))

                if trig not in valid_buckets:
                    errors.append(
                        f"bsl_precursor_level{lvl}_trigger_bucket must be one of {sorted(valid_buckets)}, got {trig}"
                    )
                if keep < 0.0 or keep > 100.0:
                    errors.append(
                        f"bsl_precursor_level{lvl}_keep_size_pct must be 0-100, got {keep}"
                    )

            # Optional logical consistency: if both levels enabled, level 2 should not keep MORE than level 1.
            if risk_cfg.get('bsl_precursor_level1_enabled', False) and risk_cfg.get('bsl_precursor_level2_enabled', False):
                keep1 = float(risk_cfg.get('bsl_precursor_level1_keep_size_pct', 100.0))
                keep2 = float(risk_cfg.get('bsl_precursor_level2_keep_size_pct', 100.0))
                if keep2 > keep1:
                    errors.append(
                        f"bsl_precursor_level2_keep_size_pct ({keep2}) should be <= level1 keep size ({keep1})"
                    )
    except Exception as e:
        errors.append(f'Error validating BSL precursor sizing config: {str(e)}')

    # ------------------------------------------------------------------
    # TP2 adverse ratchet validation
    # ------------------------------------------------------------------
    try:
        risk_cfg = cfg.get('risk', {})

        profile_mode = str(risk_cfg.get('tp2_adverse_ratchet_profile_mode', 'STATIC')).strip().upper()
        if profile_mode not in {'STATIC', 'EMA_SLOPE_AWARE', 'COMPRESSION_AWARE'}:
            errors.append("risk.tp2_adverse_ratchet_profile_mode must be STATIC, EMA_SLOPE_AWARE, or COMPRESSION_AWARE")

        def _validate_ratchet_profile(prefix, trigger_key, cap_key, duration_key):
            trigger_points = float(risk_cfg.get(trigger_key, 3.0))
            cap_points = float(risk_cfg.get(cap_key, 4.5))
            min_duration = float(risk_cfg.get(duration_key, 0.0))
            if trigger_points <= 0.0:
                errors.append(f"risk.{trigger_key} must be > 0")
            if cap_points <= trigger_points:
                errors.append(f"risk.{cap_key} must be greater than risk.{trigger_key}")
            if min_duration < 0.0:
                errors.append(f"risk.{duration_key} must be >= 0")

        _validate_ratchet_profile(
            'normal',
            'tp2_adverse_ratchet_trigger_points',
            'tp2_adverse_ratchet_cap_points',
            'tp2_adverse_ratchet_min_trigger_duration_sec',
        )
        _validate_ratchet_profile(
            'trending_down',
            'tp2_ratchet_trending_down_trigger_points',
            'tp2_ratchet_trending_down_cap_points',
            'tp2_ratchet_trending_down_min_duration_sec',
        )
        _validate_ratchet_profile(
            'normal_up',
            'tp2_ratchet_normal_up_trigger_points',
            'tp2_ratchet_normal_up_cap_points',
            'tp2_ratchet_normal_up_min_duration_sec',
        )
        _validate_ratchet_profile(
            'compression',
            'tp2_ratchet_compression_trigger_points',
            'tp2_ratchet_compression_cap_points',
            'tp2_ratchet_compression_min_duration_sec',
        )
        _validate_ratchet_profile(
            'high_vol',
            'tp2_ratchet_high_vol_trigger_points',
            'tp2_ratchet_high_vol_cap_points',
            'tp2_ratchet_high_vol_min_duration_sec',
        )

        for bool_key in [
            'tp2_ratchet_dynamic_refresh_enabled',
            'tp2_ratchet_lock_profile_after_candidate',
            'tp2_ratchet_trending_down_profile_enabled',
            'tp2_ratchet_trending_down_include_flat',
            'tp2_ratchet_trending_down_require_atr_expanding',
            'tp2_ratchet_normal_up_profile_enabled',
            'tp2_ratchet_normal_up_ratchet_enabled',
            'tp2_ratchet_compression_profile_enabled',
            'tp2_ratchet_compression_profile_active',
            'tp2_ratchet_compression_require_atr_contracting',
            'tp2_ratchet_compression_require_ema_gap_tightening',
            'tp2_ratchet_compression_use_last2',
            'tp2_ratchet_high_vol_profile_enabled',
            'tp2_ratchet_high_vol_require_atr_expanding',
        ]:
            if bool_key in risk_cfg and not isinstance(risk_cfg.get(bool_key), bool):
                errors.append(f"risk.{bool_key} must be bool")

        for num_key in [
            'tp2_ratchet_compression_atr_max',
            'tp2_ratchet_compression_atr_slope_max',
            'tp2_ratchet_compression_ema_gap_slope_max',
            'tp2_ratchet_high_vol_atr_min',
            'tp2_ratchet_high_vol_atr_slope_min',
        ]:
            if num_key in risk_cfg:
                float(risk_cfg.get(num_key))

        if 'tp2_ratchet_compression_last2_min' in risk_cfg:
            last2_min = int(risk_cfg.get('tp2_ratchet_compression_last2_min'))
            if last2_min < 0:
                errors.append("risk.tp2_ratchet_compression_last2_min must be >= 0")
    except Exception as e:
        errors.append(f"Error validating TP2 adverse ratchet config: {str(e)}")

    # ------------------------------------------------------------------
    # TP2 Recovery State Tracker Removed
    # ------------------------------------------------------------------
    # No tp2_recovery_state validation remains. Future-entry recovery sizing
    # must live in a separate explicit sizing module if reintroduced.

    # ------------------------------------------------------------------
    # Empirical Entry Permission CSV validation
    # ------------------------------------------------------------------
    try:
        epe_cfg = cfg.get("empirical_entry_permission", {})
        if not isinstance(epe_cfg, dict):
            errors.append("empirical_entry_permission must be a dict")
        else:
            required_epe_keys = {
                "enabled",
                "engine_version",
                "rules_csv_path",
                "strict_feature_validation",
                "require_unique_priorities",
                "fail_on_rule_overlap",
                "fail_on_first_entry_overlap",
                "default_unmatched_action",
                "first_entry_ignore_time_space",
                "first_entry_max_lots",
                "expiry_day_awareness_enabled",
                "expiry_day_type",
            }
            missing = sorted(required_epe_keys - set(epe_cfg.keys()))
            if missing:
                errors.append(f"empirical_entry_permission missing required keys: {missing}")
            else:
                if str(epe_cfg["engine_version"]).strip() != "csv_live_v1":
                    errors.append("empirical_entry_permission.engine_version must be csv_live_v1")

                for bool_key in [
                    "enabled",
                    "strict_feature_validation",
                    "require_unique_priorities",
                    "fail_on_rule_overlap",
                    "fail_on_first_entry_overlap",
                    "first_entry_ignore_time_space",
                    "expiry_day_awareness_enabled",
                ]:
                    if not isinstance(epe_cfg.get(bool_key), bool):
                        errors.append(f"empirical_entry_permission.{bool_key} must be bool")

                if str(epe_cfg["default_unmatched_action"]).strip().upper() not in {"BLOCK", "PROBE"}:
                    errors.append("empirical_entry_permission.default_unmatched_action must be BLOCK or PROBE")

                if str(epe_cfg["expiry_day_type"]).strip().upper() not in {"NON_EXPIRY", "EXPIRY", "UNKNOWN"}:
                    errors.append("empirical_entry_permission.expiry_day_type must be NON_EXPIRY, EXPIRY, or UNKNOWN")

                try:
                    first_lots = int(epe_cfg["first_entry_max_lots"])
                    if first_lots < 1:
                        errors.append("empirical_entry_permission.first_entry_max_lots must be >= 1")
                except Exception:
                    errors.append("empirical_entry_permission.first_entry_max_lots must be int-like")

                rules_path = resolve_empirical_entry_rules_csv_path(epe_cfg["rules_csv_path"])
                if bool(epe_cfg.get("enabled")) and not rules_path.exists():
                    errors.append(
                        "empirical_entry_permission.rules_csv_path does not exist while EPE is enabled: "
                        f"{rules_path}"
                    )

                avoid_enabled = bool(epe_cfg.get("avoid_rules_enabled", False))
                if "avoid_rules_enabled" in epe_cfg and not isinstance(epe_cfg.get("avoid_rules_enabled"), bool):
                    errors.append("empirical_entry_permission.avoid_rules_enabled must be bool")
                if bool(epe_cfg.get("enabled")) and avoid_enabled:
                    avoid_path_raw = str(epe_cfg.get("avoid_rules_csv_path", "")).strip()
                    if not avoid_path_raw:
                        errors.append(
                            "empirical_entry_permission.avoid_rules_csv_path is required when avoid_rules_enabled=True"
                        )
                    else:
                        avoid_path = resolve_empirical_avoid_rules_csv_path(avoid_path_raw)
                        if not avoid_path.exists():
                            errors.append(
                                "empirical_entry_permission.avoid_rules_csv_path does not exist while avoid_rules_enabled=True: "
                                f"{avoid_path}"
                            )
    except Exception as e:
        errors.append(f"Error validating empirical_entry_permission configuration: {str(e)}")

    return {"valid": len(errors) == 0, "errors": errors}

def _recursive_freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType(
            {
                key: _recursive_freeze(item)
                for key, item in value.items()
            }
        )
    if isinstance(value, list):
        return tuple(_recursive_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_recursive_freeze(item) for item in value)
    return value


def freeze_config(cfg: Dict[str, Any]) -> MappingProxyType:
    """Return a detached, recursively immutable configuration."""
    if not isinstance(cfg, dict):
        raise TypeError("freeze_config expects a dict")
    return _recursive_freeze(deepcopy(cfg))


def config_to_json_dict(config: Any) -> Dict[str, Any]:
    """Return a detached JSON-compatible copy of a frozen configuration."""
    def normalize(value: Any) -> Any:
        if isinstance(value, (dict, MappingProxyType)):
            return {
                str(key): normalize(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        if isinstance(value, (set, frozenset)):
            normalized = [normalize(item) for item in value]
            return sorted(
                normalized,
                key=lambda item: json.dumps(item, sort_keys=True, default=str),
            )
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, Path):
            return str(value)
        return deepcopy(value)

    payload = normalize(config)
    if not isinstance(payload, dict):
        raise TypeError("config_to_json_dict expects a mapping configuration")

    # Fail at the conversion boundary with an actionable error instead of
    # allowing requests to fail later while preparing the HTTP request.
    json.dumps(payload)
    return payload


def validate_and_freeze_config(
    config: Dict[str, Any],
) -> MappingProxyType:
    """Validate once and raise one actionable error containing all violations."""
    result = validate_config(config)
    if not result["valid"]:
        details = "\n".join(f"- {error}" for error in result["errors"])
        raise ValueError(
            "Invalid run configuration. Fix these issues in defaults.py "
            "or the profile-specific GUI fields:\n"
            f"{details}"
        )
    from myQuant.utils.clock import configure_market_timezone
    from myQuant.utils.clock import now

    configure_market_timezone(config["session"]["timezone"])
    try:
        assert_contract_snapshot_fresh(config, reference_time=now())
    except ValueError as exc:
        raise ValueError(f"Invalid run configuration: {exc}") from exc
    return freeze_config(config)


def calculate_config_hash(config: Any) -> str:
    """Return a stable SHA-256 fingerprint for mutable or frozen config."""
    def normalize(value: Any) -> Any:
        if isinstance(value, (dict, MappingProxyType)):
            return {
                str(key): normalize(item)
                for key, item in sorted(
                    value.items(),
                    key=lambda pair: str(pair[0]),
                )
            }
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        if isinstance(value, (set, frozenset)):
            normalized = [normalize(item) for item in value]
            return sorted(
                normalized,
                key=lambda item: json.dumps(item, sort_keys=True, default=str),
            )
        return value

    payload = json.dumps(
        normalize(config),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

class ConfigAccessor:
    """Strict accessor to read from frozen MappingProxyType or a plain dict."""
    def __init__(self, frozen_cfg: Any):
        if isinstance(frozen_cfg, MappingProxyType):
            self._cfg = frozen_cfg
        elif isinstance(frozen_cfg, dict):
            self._cfg = freeze_config(frozen_cfg)
        else:
            raise TypeError("ConfigAccessor requires a frozen MappingProxyType or dict")

    def get(self, path: str, default: Any = MISSING) -> Any:
        """
        Path like 'strategy.fast_ema' returns value or raises KeyError if missing and no default.
        """
        parts = path.split('.')
        curr: Any = self._cfg
        for p in parts:
            if isinstance(curr, (MappingProxyType, dict)) and p in curr:
                curr = curr[p]  # type: ignore[index]
            else:
                if default is MISSING:
                    raise KeyError(f"Missing config key: {path}")
                return default
        return curr

    # Backwards-compatible convenience helpers for common sections.
    # These keep callers throughout the codebase working (e.g. researchStrategy).
    def _section_get(self, section: str, param: str, default=MISSING):
        """Internal helper: map section+param -> get('section.param')."""
        return self.get(f"{section}.{param}", default)

    def get_strategy_param(self, param: str, default: Any = MISSING) -> Any:
        """Get value from the 'strategy' section."""
        return self._section_get("strategy", param, default)

    def get_risk_param(self, param: str, default: Any = MISSING) -> Any:
        return self._section_get("risk", param, default)

    def get_regime_param(self, param: str, default: Any = MISSING) -> Any:
        """Get value from the 'regime_detection' section."""
        return self._section_get("regime_detection", param, default)

    def get_capital_param(self, param: str, default: Any = MISSING) -> Any:
        return self._section_get("capital", param, default)

    def get_instrument_param(self, param: str, default: Any = MISSING) -> Any:
        return self._section_get("instrument", param, default)

    def get_session_param(self, param: str, default: Any = MISSING) -> Any:
        return self._section_get("session", param, default)

    def get_logging_param(self, param: str, default: Any = MISSING) -> Any:
        return self._section_get("logging", param, default)

    def get_backtest_param(self, param: str, default=MISSING):
        """Get value from the 'backtest' section (convenience for backtest callers)."""
        return self._section_get("backtest", param, default)

    def get_direction_filter(self):
    # Fail-first: config section MUST exist as per SSOT
        return self.get("direction_filter")  # Will raise KeyError if not present


    def get_current_instrument_param(self, param_name: str, default=MISSING):
        """
        Get instrument parameter for currently selected instrument from instrument_mappings (SSOT).
        
        For forward tests, uses instrument_type if available.
        For backtests, uses symbol directly (as it matches instrument names).
        
        Args:
            param_name: Parameter to get ('lot_size', 'tick_size', 'exchange', 'type')
            default: Default value if parameter not found
            
        Returns:
            Parameter value from instrument_mappings
            
        Raises:
            KeyError: If instrument not found in mappings or param doesn't exist
        """
        # Try to get instrument_type first (for forward tests)
        instrument_key = self.get_instrument_param('instrument_type', None)
        
        # Fall back to symbol (for backtests where symbol = instrument name)
        if instrument_key is None:
            instrument_key = self.get_instrument_param('symbol')
        
        instrument_mappings = self.get('instrument_mappings', {})
        
        if instrument_key not in instrument_mappings:
            if default is MISSING:
                raise KeyError(f"Instrument '{instrument_key}' not found in instrument_mappings")
            return default
            
        instrument_info = instrument_mappings[instrument_key]
        if param_name not in instrument_info:
            if default is MISSING:
                raise KeyError(f"Parameter '{param_name}' not found for instrument '{instrument_key}'")
            return default
            
        return instrument_info[param_name]

    def get_instrument_mapping_param(self, symbol: str, param_name: str, default=MISSING):
        """
        Get instrument parameter for a specific symbol from instrument_mappings (SSOT).
        
        Args:
            symbol: Instrument symbol ('NIFTY', 'BANKNIFTY', etc.)
            param_name: Parameter to get ('lot_size', 'tick_size', 'exchange', 'type')
            default: Default value if parameter not found
            
        Returns:
            Parameter value from instrument_mappings
            
        Raises:
            KeyError: If symbol not found in mappings or param doesn't exist
        """
        instrument_mappings = self.get('instrument_mappings', {})
        
        if symbol not in instrument_mappings:
            if default is MISSING:
                raise KeyError(f"Symbol '{symbol}' not found in instrument_mappings")
            return default
            
        instrument_info = instrument_mappings[symbol]
        if param_name not in instrument_info:
            if default is MISSING:
                raise KeyError(f"Parameter '{param_name}' not found for symbol '{symbol}'")
            return default
            
        return instrument_info[param_name]


def validate_instrument_consistency(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate instrument configuration consistency.
    
    Ensures:
    1. Current instrument symbol exists in instrument_mappings
    2. All required parameters exist for each instrument
    3. No conflicting definitions between sections
    
    Args:
        cfg: Configuration dictionary to validate
        
    Returns:
        Dict with validation results: {'valid': bool, 'errors': List[str]}
    """
    errors = []
    
    try:
        # Check if instrument_mappings exists
        if 'instrument_mappings' not in cfg:
            errors.append("Missing required section: instrument_mappings")
            return {"valid": False, "errors": errors}
            
        instrument_mappings = cfg['instrument_mappings']
        if not isinstance(instrument_mappings, dict):
            errors.append("instrument_mappings must be a dictionary")
            return {"valid": False, "errors": errors}
            
        # Check if current instrument_type exists in mappings (not symbol - symbols are specific contracts)
        if 'instrument' in cfg and 'instrument_type' in cfg['instrument']:
            current_instrument_type = cfg['instrument']['instrument_type']
            if current_instrument_type not in instrument_mappings:
                errors.append(f"Current instrument_type '{current_instrument_type}' not found in instrument_mappings")
        
        # Validate each instrument mapping has required parameters
        required_params = ['lot_size', 'exchange', 'tick_size', 'type']
        for symbol, mapping in instrument_mappings.items():
            if not isinstance(mapping, dict):
                errors.append(f"Instrument mapping for '{symbol}' must be a dictionary")
                continue
                
            for param in required_params:
                if param not in mapping:
                    errors.append(f"Missing required parameter '{param}' for instrument '{symbol}'")
                    
            # Validate parameter types
            if 'lot_size' in mapping:
                try:
                    lot_size = int(mapping['lot_size'])
                    if lot_size <= 0:
                        errors.append(f"Invalid lot_size for '{symbol}': must be positive integer")
                except (ValueError, TypeError):
                    errors.append(f"Invalid lot_size for '{symbol}': must be numeric")
                    
            if 'tick_size' in mapping:
                try:
                    tick_size = float(mapping['tick_size'])
                    if tick_size <= 0:
                        errors.append(f"Invalid tick_size for '{symbol}': must be positive number")
                except (ValueError, TypeError):
                    errors.append(f"Invalid tick_size for '{symbol}': must be numeric")
            
            # Exchange validation handled by WebSocket connection attempt
            # No need for upfront validation - connection failure will indicate issues
        
        # Check for minimum required instruments
        if len(instrument_mappings) == 0:
            errors.append("instrument_mappings cannot be empty")
            
    except Exception as e:
        errors.append(f"Error validating instrument configuration: {str(e)}")
    


    # BSL precursor-based pre-entry position sizing validation
    try:
        risk_cfg = cfg.get('risk', {})
        if risk_cfg.get('bsl_precursor_sizing_enabled', False):
            valid_buckets = {"LOW", "MEDIUM", "HIGH"}

            for lvl in (1, 2):
                enabled = bool(risk_cfg.get(f'bsl_precursor_level{lvl}_enabled', False))
                if not enabled:
                    continue

                trig = str(risk_cfg.get(f'bsl_precursor_level{lvl}_trigger_bucket', 'MEDIUM')).upper()
                keep = float(risk_cfg.get(f'bsl_precursor_level{lvl}_keep_size_pct', 100.0))

                if trig not in valid_buckets:
                    errors.append(
                        f"bsl_precursor_level{lvl}_trigger_bucket must be one of {sorted(valid_buckets)}, got {trig}"
                    )
                if keep < 0.0 or keep > 100.0:
                    errors.append(
                        f"bsl_precursor_level{lvl}_keep_size_pct must be 0-100, got {keep}"
                    )

            # Optional logical consistency: if both levels enabled, level 2 should not keep MORE than level 1.
            if risk_cfg.get('bsl_precursor_level1_enabled', False) and risk_cfg.get('bsl_precursor_level2_enabled', False):
                keep1 = float(risk_cfg.get('bsl_precursor_level1_keep_size_pct', 100.0))
                keep2 = float(risk_cfg.get('bsl_precursor_level2_keep_size_pct', 100.0))
                if keep2 > keep1:
                    errors.append(
                        f"bsl_precursor_level2_keep_size_pct ({keep2}) should be <= level1 keep size ({keep1})"
                    )
    except Exception as e:
        errors.append(f'Error validating BSL precursor sizing config: {str(e)}')

    return {"valid": len(errors) == 0, "errors": errors}
