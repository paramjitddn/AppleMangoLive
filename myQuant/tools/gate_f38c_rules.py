"""F3.8C intercepts new FILE_PAPER permissions inside the frozen F37-C policy."""
from bisect import bisect_right
from datetime import datetime
from types import MappingProxyType

from myQuant.tools import gate_f37c_rules as base
from myQuant.tools.gate_f37c_rules import APPLE, f1, rules
from myQuant.tools.gate_f35c import PARENT

BASE, A, B, C = CASES = ("F38-Base", "F38-A", "F38-B", "F38-C")
PARAMS = dict(green_max=4, momentum_max=40, delta_max=0, apple_min=50, fraction=.25)
PARENT_BLOCK, APPLE_BLOCK = "F38_PARENT", "F38_APPLE"
VETO = {"parent": PARENT_BLOCK, "apple": APPLE_BLOCK}


def build_case(path, case):
    if case not in CASES:
        raise ValueError("Unknown F3.8C policy")
    frozen = base.build_case(path, base.C)
    if case == BASE:
        return frozen
    cfg = f1.config_to_json_dict(frozen)
    cfg["gate_f38c"] = dict(PARAMS, case=case)
    return f1.validate_and_freeze_config(cfg)


def target(row, spec=PARAMS):
    if row["zone"] == "B" and row["entry_rule"] == PARENT:
        if (row["earlier"] < 0 < row["recent"] and row["green"] <= spec["green_max"]
                and row["momentum"] <= spec["momentum_max"] and row["delta"] <= spec["delta_max"]
                and row["atr_slope"] is not None and row["atr_slope"] > 0):
            return "parent"
    if (row["zone"] == "C" and row["entry_rule"] == APPLE and row["cohort"] == "absent"
            and row["momentum"] >= spec["apple_min"]):
        return "apple"
    return None


def action(case, group):
    if case not in CASES:
        raise ValueError("Unknown F3.8C policy")
    if case == BASE or not group:
        return "keep"
    if group == "parent" or case == C:
        return "veto"
    return "quarter" if case == B else "keep"


def install(trader):
    """F37-C resets manager.zones on each decision, including after a quarter-size entry.

    Install inside F37 so F35/F36 have already resolved the PARENT promotion.
    The ordinary classifier sees the resulting veto, including the APPLE block
    timestamp. Both permission and final admission see the same fraction.
    """
    cfg = trader.config
    spec = cfg["gate_f38c"]
    case = spec["case"]
    if (cfg["run_profile"] != "FILE_PAPER" or cfg["gate_f37c"]["case"] != base.C
            or case not in CASES[1:] or dict(spec) != dict(PARAMS, case=case)):
        raise ValueError("Expected a protected F3.8C FILE_PAPER alternative")
    strategy, manager = trader.strategy, trader.position_manager
    original = strategy._size_new_entry
    quarter = MappingProxyType(dict(manager.zones, zone_c_fraction=spec["fraction"]))
    trader.f38_actions = []

    def evaluate(decision, timestamp, price):
        meta = decision.telemetry
        rule = meta.get("matched_entry_rule_id")
        if (decision.allowed and rule in (PARENT, APPLE) and manager.entries_opened_on(timestamp)
                and rule not in strategy._zones["priority_rules"]):
            tick = trader.source.file_simulator.index
            key = meta["entry_decision_id"]
            inputs = (trader.reserve_rows if rule == PARENT else trader.apple37_rows)[-1]
            if (inputs["entry_decision_id"], inputs["engine_tick"]) != (key, tick):
                raise ValueError("Misaligned F38 permission")
            scores = list(strategy._entry_tool_history["momentum"])[-4:]
            # An absent recovery necessarily has progress >= 5 ATR, hence C.
            row = dict(engine_tick=tick, entry_decision_id=key, entry_rule=rule,
                       momentum=scores[-1], delta=scores[-1]-scores[0])
            if rule == PARENT:
                row.update(zone="B", earlier=inputs["earlier"], recent=inputs["recent"],
                           green=strategy.signal_generator.get_green_bars_count(),
                           atr_slope=strategy._tool_slope_per_tick(
                               strategy._entry_tool_history["atr"], lookback=base.PARAMS["slope_lookback"]))
            else:
                row.update(zone="C", cohort=inputs["cohort"])
            group = target(row, spec)
            change = action(case, group)
            if group:
                trader.f38_actions.append(dict(row, group=group, action=change))
            if change == "quarter":
                manager.zones = quarter
            elif change == "veto":
                block = VETO[group]
                decision = strategy.entry_permission_engine._decision(
                    allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                    reason=rules.BLOCK+block, size_scalar=0., telemetry=dict(meta,
                        permission_source="AVOID_RULE", final_action="BLOCK", final_scalar=0.,
                        avoid_action="BLOCK", avoid_rule_ids=[block], avoid_reasons=[block]))
        return original(decision, timestamp, price)

    strategy._size_new_entry = evaluate
    base.install(trader)


def collect(trader, data):
    base.collect(trader, data)
    data["f38_actions"] = trader.f38_actions


def green_count(prices, tick):
    # Frozen NIFTY signal generator retains the count through small dips.
    green = 0
    for i in range(tick-1, 0, -1):
        change = prices[i]-prices[i-1]
        if change < -.05*4:
            break
        green += change > 0
    return green


def reconstruct(d, zone, times, prices, atrs, spec):
    """Use only the raw prefix ending at this decision, even for tied timestamps."""
    tick = d["engine_tick"]
    now = times[tick-1]
    if abs(now-rules.micros(datetime.fromisoformat(d["timestamp"]))) > 1:
        raise ValueError("Wrong timestamp at F38 decision")
    scores = rules.quality_path(times[:tick], prices[:tick])
    slope = base.csv_slope(times,prices,atrs,tick)
    row = dict(engine_tick=tick, timestamp=d["timestamp"], entry_decision_id=d["entry_decision_id"],
               entry_rule=d["entry_rule"], entry_price=prices[tick-1], zone=zone, atr_slope=slope,
               momentum=scores[-1], delta=scores[-1]-scores[0])
    if d["entry_rule"] == PARENT:
        def at(seconds):
            index = bisect_right(times, now-seconds*rules.SECOND, 0, tick-1)-1
            if index < 0:
                raise ValueError("Short PARENT history")
            return prices[index]
        mid = at(10)
        row.update(earlier=round(mid-at(30),8), recent=round(prices[tick-2]-mid,8),
                   green=green_count(prices,tick))
    else:
        row.update(base.measure(spec,times[:tick],prices[:tick],atrs[:tick],d["efficiency_180s"],slope))
    row["group"] = target(row)
    return row


def audit(data, src, cfg, case):
    """Check every fill and every new veto, including re-qualifications after a block."""
    import pandas as pd
    f1.audit(data, cfg, src, reference=True)
    fills = {e["entry_decision_id"]:e for e in data["entry_sizing"]}
    spec = base.settings(cfg)
    series = None
    rows, parts = [], {}
    for d in data["decisions"]:
        if d["entry_rule"] not in (PARENT, APPLE):
            continue
        key = d["entry_decision_id"]
        e = fills.get(key)
        blocked = d["reason"].startswith(rules.BLOCK+"F38_")
        skip = d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT"
        if d["allowed"] != d["executed"] or (skip and case == BASE):
            raise ValueError("Unresolved permission in F38 evidence")
        if not blocked and not skip and (not e or e["first_trade"]):
            continue
        zone = e["zone"] if e else ("B" if d["entry_rule"] == PARENT else "C")
        if series is None:
            times, prices = rules.quotes(src)
            atrs = pd.Series(prices).diff().abs().fillna(0.).ewm(span=14,adjust=False).mean().tolist()
            series = times,prices,atrs
        row = reconstruct(d,zone,*series,spec)
        change = action(case,row["group"])
        if (blocked != (change == "veto") or (blocked and d["reason"] != rules.BLOCK+VETO[row["group"]])
                or (skip and change != "quarter") or (e and e["entry_price"] != row["entry_price"])):
            raise ValueError(f"Unexpected F38 action {src['record']}/{d['engine_tick']}")
        part = .5
        if d["entry_rule"] == APPLE:
            part = PARAMS["fraction"] if change == "quarter" else base.fraction(base.C,row)
            if (row["eligible"] or row["cohort"] == "absent") and zone != "C":
                raise ValueError("Unexpected APPLE zone")
        parts[key] = part
        row.update(action=change, fraction=part if zone=="C" and e else None,
                   lots=e["final_lots"] if e else 0, reason=d["reason"])
        rows.append(row)
    if case != BASE:
        for actual,expected in zip(data["f38_actions"],(r for r in rows if r["group"]),strict=True):
            for k,v in actual.items():
                if isinstance(v,float):
                    f1.require_equal(v,expected[k],k)
                elif v != expected[k]:
                    raise ValueError(f"Changed F38 {k}")
    for e in fills.values():
        expected = base.allocation(e,cfg["risk"],parts.get(e["entry_decision_id"],.5))
        if (e["final_lots"] != expected["zone_lots"] or e["zone_lots"] != e["final_lots"]
                or e["ordinary_lots"] != expected["ordinary_lots"] or e["zone"] != expected["zone"]
                or e["sizing_loss"] > e["zone_risk_budget"]+1e-5
                or (e["zone"] != "A" and e["zone_reserve_used"])):
            raise ValueError(f"Wrong F38 allocation {src['record']}/{e['entry_tick']}")
        for k in ("zone_risk_budget","zone_reserve_used","zone_estimated_loss"):
            f1.require_equal(e["sizing_loss" if k=="zone_estimated_loss" else k],expected[k],k)
    return rows
