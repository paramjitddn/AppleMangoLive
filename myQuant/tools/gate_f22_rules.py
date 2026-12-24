"""Gate F2.2, instance-local FILE_PAPER research only. No production imports this module."""
from datetime import datetime
from math import isfinite
from types import MappingProxyType

from myQuant.core.apple_recovery import SECOND, micros, observe
from myQuant.tools import gate_f1 as f1
from myQuant.tools.gate_e1 import APPLE
from myQuant.utils.config_helper import config_to_json_dict, validate_and_freeze_config

BASE, A, B = f1.ZERO, "F2A", "F2B"
BLOCK = "APPLE_F22"
REASON = "AVOID_RULE_BLOCK:" + BLOCK
PARAMS = dict(efficiency_below=.125, offsets=(12, 11, 10, 9, 8), minimum_hits=3,
              persistent_fraction=.75, period=30, max_gap=5)


def build_case(path, case):
    frozen = f1.build_case(path, BASE)
    if case == BASE:
        return frozen
    if case not in (A, B):
        raise ValueError("Unknown F2.2 policy")
    cfg = config_to_json_dict(frozen)
    cfg["gate_f22"] = dict(PARAMS, case=case, threshold=cfg["risk"]["zone_sizing"]["apple_move_atr_max"])
    return validate_and_freeze_config(cfg)


def action(case, group):
    if case in (A, B) and group == "absent":
        return "veto"
    if case == B and group == "persistent":
        return "resize"
    return "unchanged"


def screen(data, src, spec):
    """Reconstruct F1 eligibility from the original quotes, never from F2.1 results."""
    import pandas as pd

    entries = {e["entry_decision_id"]: e for e in data["entry_sizing"]}
    rows = []
    events = []
    for d in data["decisions"]:
        if d["allowed"] != d["executed"] or d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT":
            raise ValueError("Cannot infer F1 reuse with an unfilled permission or zero-lot skip")
        if d["executed"] and d["entry_rule"] == APPLE:
            e = entries[d["entry_decision_id"]]
            if not e["first_trade"]:
                events.append((d, e))
    if not events:
        return rows
    frame = pd.read_csv(src["path"], comment="#", usecols=["timestamp", "price"])
    ts = frame.timestamp
    times = (pd.to_datetime(ts, unit="ms", utc=True) if pd.api.types.is_numeric_dtype(ts)
             else pd.to_datetime(ts, format="mixed", utc=True)).to_numpy(dtype="datetime64[us]").astype("int64")
    prices = frame.price.astype(float)
    # FILE_PAPER feeds the tick price as H/L/C to IncrementalATR(14).
    atrs = prices.diff().abs().fillna(0.).ewm(span=14, adjust=False).mean().to_numpy()
    prices = prices.to_numpy()
    if (len(times) != data["sessions"][0]["available_ticks"] or (times[1:] < times[:-1]).any()
            or not all(isfinite(v) for v in prices)):
        raise ValueError(f"Invalid F1 recording: {src['path']}")
    for d, e in events:
        tick = e["entry_tick"]
        if (times[tick-1] != micros(datetime.fromisoformat(e["entry_time"]))
                or prices[tick-1] != e["entry_price"]):
            raise ValueError("F1 tick does not match the archived entry")
        row = observe(spec, times[:tick], prices[:tick], atrs[:tick], d["efficiency_180s"])
        if row["progress"] is not None and row["progress"] >= spec["threshold"] and e["zone"] != "C":
            raise ValueError("Extended APPLE outside Zone C")
        rows.append(dict(entry_decision_id=d["entry_decision_id"], engine_tick=tick, **row))
    return rows


def install(trader):
    """Intercept only new, previously allowed paper BUYs before normal zone sizing."""
    cfg = trader.config
    if (cfg["run_profile"], cfg["execution"]["kind"], cfg["capital"]["kind"],
            cfg["data_source"]["kind"], cfg["file_apple_protection"]) != (
            "FILE_PAPER", "PAPER", "DUMMY", "FILE", True):
        raise ValueError("Gate F2.2 requires protected FILE_PAPER")
    spec = cfg["gate_f22"]
    if spec["case"] not in (A, B):
        raise ValueError("Research policy required")
    strategy, manager = trader.strategy, trader.position_manager
    size = strategy._size_new_entry
    normal = manager.zones
    raised = MappingProxyType(dict(normal, zone_c_fraction=spec["persistent_fraction"]))
    trader.f22_rows, trader.f22_error = [], None

    def evaluate(decision, timestamp, price):
        # Bind the same immutable fraction at permission and final admission.
        # Reset on every new decision, including other rules and retries.
        manager.zones = normal
        try:
            meta = decision.telemetry
            if (decision.allowed and meta.get("matched_entry_rule_id") == APPLE
                    and manager.entries_opened_on(timestamp) > 0):
                window = strategy._preentry_market_window
                tick = trader.source.file_simulator.index
                if window.last != timestamp or tick != trader._engine_tick_count + 1:
                    raise ValueError("Misaligned F2.2 decision tick")
                times, prices, atrs = zip(*((micros(q[0]), q[1], q[3]) for q in window.quotes))
                protection = meta.get("apple_protection") or {}
                eff = (protection.get("recovery_efficiency_180s")
                       if protection.get("recovery_efficiency_180s_status") == "ok" else None)
                row = observe(spec, times, prices, atrs, eff)
                trader.f22_rows.append(dict(entry_decision_id=meta["entry_decision_id"],
                                            engine_tick=tick, **row))
                change = action(spec["case"], row["cohort"])
                if change == "veto":
                    decision = strategy.entry_permission_engine._decision(
                        allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                        reason=REASON, size_scalar=0.0, telemetry=dict(meta,
                            permission_source="AVOID_RULE", final_action="BLOCK", final_scalar=0.,
                            avoid_action="BLOCK", avoid_rule_ids=[BLOCK], avoid_reasons=[BLOCK]))
                elif change == "resize":
                    manager.zones = raised
            return size(decision, timestamp, price)
        except Exception as exc:
            trader.f22_error = exc
            raise

    strategy._size_new_entry = evaluate


def collect(trader, data):
    if trader.f22_error is not None:
        raise RuntimeError("F2.2 observation failed") from trader.f22_error
    data["apple_decisions"] = trader.f22_rows
