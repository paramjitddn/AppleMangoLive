"""F3.7C sizing overlay for one F3.6C FILE_PAPER instance. No live imports."""
from bisect import bisect_right
from datetime import datetime
from decimal import Decimal
from math import isfinite
from time import perf_counter_ns
from types import MappingProxyType

from myQuant.core import apple_recovery as recovery
from myQuant.core.transaction_costs import decimal_rates
from myQuant.core.zone_sizing import size
from myQuant.tools import gate_f36c as prior
from myQuant.tools.gate_f36c import f1, rules

BASE, A, B, C = CASES = ("F37-Base", "F37-A", "F37-B", "F37-C")
APPLE = f1.e1.APPLE
PARAMS = dict(premium_min=300, recent_seconds=10, slope_lookback=3,
              restricted=.5, intermediate=.75, ordinary=1.)


def build_case(path, case):
    if case not in CASES:
        raise ValueError("Unknown F3.7C policy")
    base = prior.build_case(path)
    if case == BASE:
        return base
    cfg = f1.config_to_json_dict(base)
    cfg["gate_f37c"] = dict(PARAMS, case=case)
    return f1.validate_and_freeze_config(cfg)


def settings(cfg):
    zones = cfg["risk"]["zone_sizing"]
    return dict(zones["f32_observation"], threshold=zones["apple_move_atr_max"])


def fraction(case, row):
    if case not in CASES:
        raise ValueError("Unknown F3.7C policy")
    if case == BASE or not row["eligible"] or case == C and row["weak"]:
        return PARAMS["restricted"]
    return PARAMS["intermediate"] if case == A else PARAMS["ordinary"]


def measure(spec, times, prices, atrs, efficiency, slope):
    """All arrays end at the decision tick. The surrender window excludes that tick."""
    row = recovery.observe(spec, times, prices, atrs, efficiency)
    group = row["cohort"]
    if group == "persistent":
        row.update(recovery.metrics(spec, times, prices, atrs))
    k = bisect_right(times, times[-1]-PARAMS["recent_seconds"]*recovery.SECOND, 0, len(times)-1)-1
    move = round(prices[-2]-prices[k], 8) if k >= 0 else None
    ready = move is not None and slope is not None and isfinite(slope)
    eligible = ready and (group == "higher_efficiency" or
                          group == "persistent" and row["exhaustion"] is False)
    weak = (eligible and group == "higher_efficiency" and prices[-1] >= PARAMS["premium_min"]
            and slope < 0 and move < 0)
    return dict(row, pre10=move, atr_slope=slope, eligible=eligible, weak=weak)


def install(trader):
    """Keep the F36 PARENT workflow. Bind one C fraction to sizing and final admission."""
    cfg = trader.config
    spec = cfg["gate_f37c"]
    case = spec["case"]
    if (case not in CASES[1:] or dict(spec) != dict(PARAMS, case=case)
            or cfg["run_profile"] != "FILE_PAPER"):
        raise ValueError("Expected a F3.7C FILE_PAPER alternative")
    prior.install(trader)
    manager, strategy = trader.position_manager, trader.strategy
    normal, allocate = manager.zones, strategy._size_new_entry
    if normal["zone_c_fraction"] != .5 or normal["reserve_points"] != 1:
        raise ValueError("Unexpected base sizing")
    policy = settings(cfg)
    variants = {f: MappingProxyType(dict(normal, zone_c_fraction=f)) for f in (.75, 1.)}
    trader.apple37_rows, trader.apple37_error = [], None

    def evaluate(decision, timestamp, price):
        # Final admission calls zone_entry_size again. Like F2.3B, keep this
        # fraction for both calls, then reset before ANY next decision.
        manager.zones = normal
        try:
            meta = decision.telemetry
            if (not decision.allowed or meta.get("matched_entry_rule_id") != APPLE
                    or not manager.entries_opened_on(timestamp)):
                return allocate(decision, timestamp, price)
            start = perf_counter_ns()
            window = strategy._preentry_market_window
            tick = trader.source.file_simulator.index
            if (window.last != timestamp or tick != trader._engine_tick_count+1
                    or window.quotes[-1][1] != price):
                raise ValueError("Misaligned APPLE window")
            info = meta.get("apple_protection") or {}
            eff = (info.get("recovery_efficiency_180s")
                   if info.get("recovery_efficiency_180s_status") == "ok" else None)
            values = zip(*((recovery.micros(q[0]), q[1], q[3]) for q in window.quotes))
            slope = strategy._tool_slope_per_tick(strategy._entry_tool_history["atr"],
                                                  lookback=spec["slope_lookback"])
            row = measure(policy, *values, eff, slope)
            selected = fraction(case, row)
            manager.zones = variants.get(selected, normal)
            elapsed = perf_counter_ns()-start
            trader.apple37_rows.append(dict(row, engine_tick=tick, entry_decision_id=meta["entry_decision_id"],
                                            fraction=selected, measurement_ns=elapsed))
            return allocate(decision, timestamp, price)
        except Exception as exc:
            manager.zones = normal
            trader.apple37_error = exc
            raise

    strategy._size_new_entry = evaluate


def collect(trader, data):
    prior.collect(trader, data)
    if trader.apple37_error is not None:
        raise RuntimeError("F3.7C measurement failed") from trader.apple37_error
    data["apple37"] = trader.apple37_rows


def csv_slope(times, prices, atrs, tick):
    # The strategy caches consecutive identical timestamp/price observations.
    i, samples = tick-1, []
    length = PARAMS["slope_lookback"]
    while i >= 0 and len(samples) <= length:
        while i and times[i] == times[i-1] and prices[i] == prices[i-1]:
            i -= 1
        samples.append(atrs[i])
        i -= 1
    return (samples[0]-samples[-1])/length if len(samples) > length else None


def screen(data, src, spec):
    """Reconstruct eligible decisions from raw CSV prefixes, independent of the runtime overlay."""
    import pandas as pd
    decisions = {d["entry_decision_id"]: d for d in data["decisions"] if d["entry_rule"] == APPLE}
    if any(d["allowed"] != d["executed"] or d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT"
           for d in decisions.values()):
        raise ValueError("Cannot reuse an unresolved or zero-lot APPLE decision")
    entries = [e for e in data["entry_sizing"] if e["entry_rule"] == APPLE and not e["first_trade"]]
    if not entries:
        return []
    times, prices = rules.quotes(src)
    atrs = pd.Series(prices).diff().abs().fillna(0.).ewm(span=14, adjust=False).mean().tolist()
    rows = []
    for e in entries:
        tick, key = e["entry_tick"], e["entry_decision_id"]
        d = decisions[key]
        if (tick != d["engine_tick"] or prices[tick-1] != e["entry_price"]
                or abs(times[tick-1]-recovery.micros(datetime.fromisoformat(e["entry_time"]))) > 1):
            raise ValueError(f"Misaligned archived APPLE trade {src['record']}/{tick}")
        slope = csv_slope(times, prices, atrs, tick)
        row = measure(spec, times[:tick], prices[:tick], atrs[:tick], d["efficiency_180s"], slope)
        if row["eligible"] and (e["zone"] != "C" or e["avoid_action"] != "NONE"):
            raise ValueError("Recovery outside the approved sizing scope")
        rows.append(dict(row, entry_decision_id=key, engine_tick=tick))
    return rows


def allocation(e, risk, part):
    """Use chronological remaining risk and the same whole-lot calculator for every policy."""
    price = Decimal(str(e["entry_price"]))
    unit = e["lot_size"]
    cash = Decimal(300000+prior.policy.RESERVE)
    first = e["first_trade"]
    return size(dict(risk["zone_sizing"], zone_c_fraction=part),
                zone="B" if first else e["zone"], first=first, unit=unit, entry=price,
                adverse=max(Decimal(0), price-13), rates=decimal_rates(risk), available=cash,
                ordinary=Decimal(300000), per_trade=Decimal(30000),
                daily=Decimal(str(e["daily_remaining"])), opening_limit=Decimal(15000),
                upper=2 if first else int(cash//(price*unit)))


def audit(data, src, cfg, case):
    # F1 owns the common checks. Replace its fixed half-C assumption with
    # an exact budget, reserve, buffered loss and lot reconciliation for every fill.
    f1.audit(data, cfg, src, reference=True)
    rows = screen(data, src, settings(cfg))
    if case != BASE:
        for row, actual in zip(rows, data["apple37"], strict=True):
            for k, v in row.items():
                if isinstance(v, float):
                    f1.require_equal(actual[k], v, f"{src['record']}/{row['engine_tick']} {k}")
                elif actual[k] != v:
                    raise ValueError(f"Changed recovery input {k} at {src['record']}/{row['engine_tick']}")
            if actual["fraction"] != fraction(case, row):
                raise ValueError("Unexpected recovery sizing")
            row["measurement_ns"] = actual["measurement_ns"]
    keyed = {r["entry_decision_id"]:r for r in rows}
    for e in data["entry_sizing"]:
        r = keyed.get(e["entry_decision_id"])
        part = fraction(case, r) if r else .5
        expected = allocation(e, cfg["risk"], part)
        if (e["zone"] != expected["zone"] or e["final_lots"] != expected["zone_lots"]
                or e["zone_lots"] != e["final_lots"] or e["ordinary_lots"] != expected["ordinary_lots"]):
            raise ValueError(f"Wrong allocation {src['record']}/{e['entry_tick']}")
        for k in ("zone_risk_budget", "zone_reserve_used", "zone_estimated_loss"):
            f1.require_equal(e["sizing_loss" if k == "zone_estimated_loss" else k], expected[k], k)
        if e["sizing_loss"] > e["zone_risk_budget"]+1e-5 or (e["zone"] != "A" and e["zone_reserve_used"]):
            raise ValueError("Risk or reserve limit exceeded")
        if r:
            r.update(lots=e["final_lots"], entry_price=e["entry_price"], zone=e["zone"])
            if r["eligible"]:
                r["sizes"] = {c: allocation(e, cfg["risk"], fraction(c, r))["zone_lots"] for c in CASES}
    return rows
