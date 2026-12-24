"""Graduated Zone C sizing for a single protected FILE_PAPER instance only."""
from types import MappingProxyType

from myQuant.core.apple_recovery import SECOND, metrics, micros, observe
from myQuant.tools import gate_f22 as prior
from myQuant.tools.gate_f22_rules import APPLE, BASE, B as F2B
from myQuant.utils.config_helper import config_to_json_dict, validate_and_freeze_config

A, B = "F23A", "F23B"
CASES = (BASE, F2B, A, B)


def build_case(path, case):
    if case not in (A, B):
        raise ValueError("Expected a graduated research policy")
    cfg = config_to_json_dict(prior.build_case(path, F2B))
    spec = cfg.pop("gate_f22")
    spec.update(case=case, absent_fraction=.25, default_fraction=.5,
                changes=10, min_up=4, min_atr_ratio=1.)
    cfg["gate_f23b"] = spec
    return validate_and_freeze_config(cfg)


def fraction(case, row, spec):
    """Only used for non-first APPLE sizing. None denotes the old F2B veto."""
    group = row["cohort"]
    if case == BASE:
        return spec["default_fraction"]
    if case not in (F2B, A, B):
        raise ValueError("Unknown policy")
    if group == "absent":
        return None if case == F2B else spec["absent_fraction"]
    if group == "persistent" and (case != B or row.get("exhaustion") is False):
        return spec["persistent_fraction"]
    # Missing additional history cannot justify the B increase.
    return spec["default_fraction"]


def quotes(src):
    """Same price and ATR stream as the F2.2 screening pass."""
    import pandas as pd

    frame = pd.read_csv(src["path"], comment="#", usecols=["timestamp", "price"])
    ts, price = frame.timestamp, frame.price.astype(float)
    times = (pd.to_datetime(ts, unit="ms", utc=True) if pd.api.types.is_numeric_dtype(ts)
             else pd.to_datetime(ts, format="mixed", utc=True)).to_numpy(dtype="datetime64[us]").astype("int64")
    atr = price.diff().abs().fillna(0.).ewm(span=14, adjust=False).mean()
    return times, price.to_numpy(), atr.to_numpy()


def enrich(records, src, spec):
    """Add the same decision-time evidence to archived paths, in memory only."""
    rows = [r for data in records for r in data["apple_decisions"] if r["cohort"] == "persistent"]
    if rows:
        times, prices, atrs = quotes(src)
        for r in rows:
            i = r["engine_tick"]
            r.update(metrics(spec, times[:i].tolist(), prices[:i].tolist(), atrs[:i].tolist()))


def install(trader):
    """The selected ceiling must survive both sizing and final BUY admission."""
    cfg = trader.config
    if (cfg["run_profile"], cfg["execution"]["kind"], cfg["capital"]["kind"],
            cfg["data_source"]["kind"], cfg["file_apple_protection"]) != (
            "FILE_PAPER", "PAPER", "DUMMY", "FILE", True):
        raise ValueError("F2.3B requires protected FILE_PAPER")
    spec = cfg["gate_f23b"]
    if spec["case"] not in (A, B):
        raise ValueError("Unknown graduated policy")
    strategy, manager = trader.strategy, trader.position_manager
    size, normal = strategy._size_new_entry, manager.zones
    policies = {f: MappingProxyType(dict(normal, zone_c_fraction=f))
                for f in (spec["absent_fraction"], spec["persistent_fraction"])}
    trader.graduated_rows, trader.graduated_error = [], None

    def evaluate(decision, timestamp, price):
        manager.zones = normal
        try:
            meta = decision.telemetry
            if (not decision.allowed or meta.get("matched_entry_rule_id") != APPLE
                    or not manager.entries_opened_on(timestamp)):
                return size(decision, timestamp, price)
            window = strategy._preentry_market_window
            tick = trader.source.file_simulator.index
            if window.last != timestamp or tick != trader._engine_tick_count + 1:
                raise ValueError("Misaligned APPLE decision")
            times, prices, atrs = zip(*((micros(q[0]), q[1], q[3]) for q in window.quotes))
            info = meta.get("apple_protection") or {}
            eff = (info.get("recovery_efficiency_180s")
                   if info.get("recovery_efficiency_180s_status") == "ok" else None)
            row = observe(spec, times, prices, atrs, eff)
            if row["cohort"] == "persistent":
                row.update(metrics(spec, times, prices, atrs))
            selected = fraction(spec["case"], row, spec)
            manager.zones = policies.get(selected, normal)
            result = size(decision, timestamp, price)
            trader.graduated_rows.append(dict(row, entry_decision_id=meta["entry_decision_id"],
                                               engine_tick=tick, applied_fraction=selected))
            return result
        except Exception as exc:
            trader.graduated_error = exc
            raise

    strategy._size_new_entry = evaluate


def collect(trader, data):
    if trader.graduated_error is not None:
        raise RuntimeError("Graduated sizing failed") from trader.graduated_error
    data["apple_decisions"] = trader.graduated_rows
