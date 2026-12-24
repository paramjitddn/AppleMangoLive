"""F3.4A research only. One FILE_PAPER strategy instance, no production imports."""
from bisect import bisect_right
from datetime import datetime
from math import fsum, isfinite
from types import MappingProxyType

from myQuant.core.apple_recovery import SECOND, micros
from myQuant.tools import gate_f1 as f1
from myQuant.utils.config_helper import config_to_json_dict, validate_and_freeze_config

BASE, A, B, C = CASES = (f1.ZERO, "F34A", "F34B", "F34C")
PARENT = "ENTRY_PARENT_EMA0275_040_ATR020_035_SHLT70"
E, F = "F33E", "F33F"
ACTIONS = {BASE: ("keep", "keep"), A: ("reduce", "reduce"),
           B: ("avoid", "reduce"), C: ("avoid", "avoid")}
PARAMS = dict(late_ist="14:30:00", seconds=10, min_slope=.10, lookbacks=(180, 30))
BLOCK = "AVOID_RULE_BLOCK:"


def build_case(path, case):
    cfg = config_to_json_dict(f1.build_case(path, BASE))
    if case == BASE:
        return validate_and_freeze_config(cfg)
    cfg["gate_f34a"] = dict(PARAMS, case=case, actions=ACTIONS[case])
    return validate_and_freeze_config(cfg)


def action(case, signal):
    if signal is None:
        return "keep"
    return ACTIONS[case][(E, F).index(signal)]


def classify(clock, move180, move30, delta, scores, steps, slope, spec):
    if move180 is None:
        return None
    if move180 < 0 and clock >= spec["late_ist"] and delta == 0:
        return E
    if (move180 > 0 and move30 is not None and move30 > 0 and slope is not None
            and slope >= spec["min_slope"] and scores[0] < scores[1] == scores[2]
            and 0 < steps[1] < steps[0]):
        return F
    return None


def quality_path(times, prices):
    # The score updates on raw ticks. Consecutive identical (time, price)
    # observations share the strategy snapshot from the first occurrence.
    k = len(prices)-1
    out = []
    for _ in range(4):
        while k > 0 and times[k] == times[k-1] and prices[k] == prices[k-1]:
            k -= 1
        if k < 10:
            raise ValueError("Insufficient PARENT quality history")
        move = prices[k]-prices[k-1]
        out.append(50 if not move else 10*sum(
            (prices[i]-prices[i-1])*move > 0 for i in range(k-9, k+1)))
        k -= 1
    return out[::-1]


def measure(times, prices, now, spec, *, delta=None, scores=None):
    """Both sequences end at this decision, even when subsequent times tie."""
    end = len(times)-1
    if end < 2 or len(prices) != len(times) or times[end] != micros(now):
        raise ValueError("Misaligned PARENT history")
    def anchor(sec):
        return bisect_right(times, times[end]-sec*SECOND)-1
    def move(sec):
        i = anchor(sec)
        return None if i < 0 else round(float(prices[end]-prices[i]), 8)

    m180, m30 = map(move, spec["lookbacks"])
    if m180 is None:
        return dict(signal=None, move180=None, move30=m30, status="short_history")
    if scores is None or delta is None:
        path = quality_path(times, prices)
        if scores is None:
            scores = path[-3:]
        if delta is None:
            delta = path[-1]-path[0]
    steps = [round(float(prices[i]-prices[i-1])*100) for i in (end-1, end)]
    # OLS in points/second, including the last quote at/before the left
    # boundary and excluding the decision tick. Keep all duplicate timestamps.
    j = anchor(spec["seconds"])
    xs = [(int(t)-int(times[end]))/SECOND for t in times[j:end]]
    mean = fsum(xs)/len(xs)
    den = fsum((x-mean)**2 for x in xs)
    slope = (fsum((x-mean)*float(y-prices[j]) for x,y in zip(xs, prices[j:end]))/den
             if den else None)
    clock = now.strftime("%H:%M:%S")
    signal = classify(clock, m180, m30, delta, scores, steps, slope, spec)
    return dict(signal=signal, move180=m180, move30=m30, status="measured",
                momentum_delta=delta, scores=list(scores), previous_paise=steps[0],
                final_paise=steps[1], slope=slope, slope_quotes=len(xs))


def quotes(src):
    import pandas as pd
    df = pd.read_csv(src["path"], comment="#", usecols=["timestamp", "price"], skipinitialspace=True)
    ts = df.timestamp
    ts = (pd.to_datetime(ts, unit="ms", utc=True) if pd.api.types.is_numeric_dtype(ts)
          else pd.to_datetime(ts, format="mixed", utc=True))
    times = ts.array.as_unit("us").asi8.tolist()
    prices = df.price.astype(float).tolist()
    if (not prices or not ts.is_monotonic_increasing or ts.isna().any()
            or not all(isfinite(x) and x > 0 for x in prices)):
        raise ValueError(f"Invalid recording {src['path']}")
    return times, prices


def from_csv(stream, tick, stamp, price, spec, **kwargs):
    times, prices = stream
    if not 0 < tick <= len(times) or prices[tick-1] != price:
        raise ValueError("PARENT entry tick/price mismatch")
    now = datetime.fromisoformat(stamp)
    return measure(times[:tick], prices[:tick], now, spec, **kwargs)


def install(trader):
    cfg = trader.config
    if (cfg["run_profile"], cfg["execution"]["kind"], cfg["capital"]["kind"],
            cfg["data_source"]["kind"], cfg["file_apple_protection"]) != (
            "FILE_PAPER", "PAPER", "DUMMY", "FILE", True):
        raise ValueError("Gate F3.4A requires protected FILE_PAPER")
    spec = cfg["gate_f34a"]
    case = spec["case"]
    if case not in CASES[1:] or tuple(spec["actions"]) != ACTIONS[case]:
        raise ValueError("Invalid F3.4A case")
    strategy = trader.strategy
    original, normal = strategy._size_new_entry, strategy._zones
    if (not normal or normal["zone_c_fraction"] != .5 or normal["special_reserve"]
            or PARENT in (*normal["priority_rules"], *normal["reduced_rules"])):
        raise ValueError("Expected ordinary PARENT with no special reserve")
    reduced = MappingProxyType(dict(normal, reduced_rules=(*normal["reduced_rules"], PARENT)))
    trader.parent_rows, trader.parent_error = [], None

    def evaluate(decision, timestamp, price):
        meta = decision.telemetry
        if (not decision.allowed or meta.get("matched_entry_rule_id") != PARENT
                or not trader.position_manager.entries_opened_on(timestamp)):
            return original(decision, timestamp, price)
        try:
            tick = trader.source.file_simulator.index
            window = strategy._preentry_market_window
            if (window.last != timestamp or tick != trader._engine_tick_count + 1
                    or window.quotes[-1][1] != price):
                raise ValueError("PARENT decision is out of sync")
            quotes_now = list(window.quotes)
            if window.quote_before_boundary is not None:
                quotes_now.insert(0, window.quote_before_boundary)
            times = [micros(q[0]) for q in quotes_now]
            prices = [q[1] for q in quotes_now]
            hist = list(strategy._entry_tool_history["momentum"])[-4:]
            if len(hist) != 4 or None in hist:
                raise ValueError("Missing PARENT score history")
            info = measure(times, prices, timestamp, spec, scores=hist[-3:], delta=hist[-1]-hist[0])
            change = action(case, info["signal"])
            trader.parent_rows.append(dict(info, engine_tick=tick, entry_price=price,
                timestamp=timestamp.isoformat(), entry_decision_id=meta["entry_decision_id"], action=change))
            if change == "avoid":
                block = info["signal"]
                decision = strategy.entry_permission_engine._decision(
                    allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                    reason=BLOCK+block, size_scalar=0., telemetry=dict(meta,
                        permission_source="AVOID_RULE", final_action="BLOCK", final_scalar=0.,
                        avoid_action="BLOCK", avoid_rule_ids=[block], avoid_reasons=[block]))
            elif change == "reduce":
                # The regular allocator carries zone C through final admission.
                # Restore immediately, including on errors, retries and zero lots.
                strategy._zones = reduced
            return original(decision, timestamp, price)
        except Exception as exc:
            trader.parent_error = exc
            raise
        finally:
            strategy._zones = normal

    strategy._size_new_entry = evaluate


def collect(trader, data):
    if trader.parent_error is not None:
        raise RuntimeError("PARENT measurement failed") from trader.parent_error
    data["parent_decisions"] = trader.parent_rows
