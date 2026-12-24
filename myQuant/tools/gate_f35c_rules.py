"""F3.5C. Protected PARENT reserve decisions on a single FILE_PAPER instance."""
from bisect import bisect_right
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType

from myQuant.core.transaction_costs import decimal_rates
from myQuant.core.zone_sizing import size
from myQuant.tools import gate_f34c as prior
from myQuant.tools.gate_f34a import PARENT, f1, rules

BASE, A, B, C = CASES = ("F35-0", "F35-A", "F35-B", "F35-C")
RESERVE = 100_000
PARAMS = dict(momentum_below=50, earlier_seconds=30, recent_seconds=10)


def build_case(path, case):
    if case not in CASES:
        raise ValueError("Unknown F3.5C case")
    cfg = f1.config_to_json_dict(prior.protected_config(path))
    # Existing Zone A strategies have the same access to capital in all four cases.
    cfg["risk"]["zone_sizing"]["special_reserve"] = RESERVE
    cfg["gate_f35c"] = dict(PARAMS, case=case)
    return f1.validate_and_freeze_config(cfg)


def measure(times, prices, now, spec, history=None):
    """Inputs end on the current tick. Both price windows exclude that tick."""
    scores = rules.quality_path(times, prices) if history is None else history
    if len(scores) != 4 or None in scores:
        raise ValueError("Missing PARENT momentum history")
    row = rules.measure(times, prices, now, rules.PARAMS,
                        scores=scores[-3:], delta=scores[-1]-scores[0])
    if row["status"] != "measured" or spec["recent_seconds"] != rules.PARAMS["seconds"]:
        raise ValueError("Incomplete or inconsistent PARENT window")
    def anchor(seconds):
        return bisect_right(times, times[-1]-seconds*rules.SECOND)-1
    left, middle = anchor(spec["earlier_seconds"]), anchor(spec["recent_seconds"])
    threshold = spec["momentum_below"]
    row.update(earlier=round(prices[middle]-prices[left], 8),
               recent=round(prices[-2]-prices[middle], 8),
               weak=scores[-1] < threshold and min(scores[-3:-1]) < threshold)
    return row


def promote(case, row):
    """A veto has precedence. Equal lot ceilings never require a new path."""
    if case not in CASES:
        raise ValueError("Unknown F3.5C case")
    if row["signal"] or case == BASE or row["funded"] <= row["ordinary"]:
        return False
    if case == B:
        return row["slope"] is not None and not (row["weak"] and row["slope"] > 0)
    if case == C:
        return not (row["weak"] and row["earlier"] < 0 < row["recent"])
    return True


def capacity(e, risk):
    """Recompute both ceilings from the risk available immediately before the fill."""
    price = Decimal(str(e["entry_price"]))
    cash = Decimal(300000 + RESERVE)
    unit = e["lot_size"]
    result = size(risk["zone_sizing"], zone="A", first=False, unit=unit, entry=price,
                  adverse=max(Decimal(0), price-13), rates=decimal_rates(risk),
                  available=cash, ordinary=Decimal(300000), per_trade=Decimal(30000),
                  daily=Decimal(str(e["daily_remaining"])), opening_limit=Decimal(15000),
                  upper=int(cash // (price*unit)))
    return result["ordinary_lots"], result["zone_lots"]


def install(trader):
    """Use the reviewed F3.3E/F screens and F3.4C repeat guard before allocating."""
    cfg = trader.config
    if (cfg["run_profile"], cfg["execution"]["kind"], cfg["capital"]["kind"],
            cfg["data_source"]["kind"], cfg["file_apple_protection"]) != (
            "FILE_PAPER", "PAPER", "DUMMY", "FILE", True):
        raise ValueError("F3.5C requires protected FILE_PAPER")
    spec = cfg["gate_f35c"]
    strategy, manager = trader.strategy, trader.position_manager
    original, normal = strategy._size_new_entry, strategy._zones
    if (spec["case"] not in CASES or dict(spec) != dict(PARAMS, case=spec["case"])
            or cfg["gate_f34a"]["case"] != rules.C or not cfg["gate_f34c"]["retain_f33f_on_repeat"]
            or not normal or normal["special_reserve"] != RESERVE
            or PARENT in (*normal["priority_rules"], *normal["reduced_rules"])):
        raise ValueError("Unexpected PARENT policy")
    priority = MappingProxyType(dict(normal, priority_rules=(*normal["priority_rules"], PARENT)))
    rows = trader.reserve_rows = []
    trader.reserve_error = None
    previous = None

    def evaluate(decision, timestamp, price):
        nonlocal previous
        try:
            meta = decision.telemetry
            if (not decision.allowed or meta.get("matched_entry_rule_id") != PARENT
                    or not manager.entries_opened_on(timestamp)):
                return original(decision, timestamp, price)
            tick = trader.source.file_simulator.index
            window = strategy._preentry_market_window
            if (window.last != timestamp or tick != trader._engine_tick_count + 1
                    or window.quotes[-1][1] != price):
                raise ValueError("Misaligned F3.5C decision")
            quotes = list(window.quotes)
            if window.quote_before_boundary is not None:
                quotes.insert(0, window.quote_before_boundary)
            times, prices = zip(*((rules.micros(q[0]), q[1]) for q in quotes))
            history = list(strategy._entry_tool_history["momentum"])[-4:]
            row = measure(times, prices, timestamp, spec, history)
            if (previous and not row["signal"]
                    and prior.repeats_veto(previous, timestamp, price, tick, window.quotes)):
                row["signal"] = prior.REPEAT
            row.update(engine_tick=tick, timestamp=timestamp.isoformat(), entry_price=price,
                       entry_decision_id=meta["entry_decision_id"], action="avoid" if row["signal"] else "keep")
            if row["signal"] != prior.REPEAT:
                previous = row
            rows.append(row)
            if row["signal"]:
                block = row["signal"]
                decision = strategy.entry_permission_engine._decision(
                    allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                    reason=rules.BLOCK+block, size_scalar=0., telemetry=dict(meta,
                        permission_source="AVOID_RULE", final_action="BLOCK", final_scalar=0.,
                        avoid_action="BLOCK", avoid_rule_ids=[block], avoid_reasons=[block]))
            else:
                unit = int(manager.config_accessor.get_current_instrument_param("lot_size"))
                stop = price - (decision.bsl_points if decision.bsl_points is not None else strategy.base_sl_points)
                plan = manager.zone_entry_size(price, stop, timestamp, "A", lot_size=unit)
                row.update(ordinary=plan["ordinary_lots"], funded=plan["zone_lots"])
                if promote(spec["case"], row):
                    strategy._zones = priority
            return original(decision, timestamp, price)
        except Exception as exc:
            trader.reserve_error = exc
            raise
        finally:
            strategy._zones = normal

    strategy._size_new_entry = evaluate


def collect(trader, data):
    if trader.reserve_error is not None:
        raise RuntimeError("PARENT reserve decision failed") from trader.reserve_error
    data["reserve_decisions"] = trader.reserve_rows
