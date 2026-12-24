"""Three-zone sizing. Only pre-entry evidence can select a zone.

The special reserve is premium cash. It never contributes to either loss
budget. The one-point reserve is a sizing distance, never a stop change.
"""
from datetime import timedelta
from decimal import Decimal
from math import isfinite

from myQuant.core.apple_observations import measure, observation_metrics
from myQuant.core.transaction_costs import affordable_lots, round_trip_cost


def zone_policy(config):
    policy = config.get("risk", {}).get("zone_sizing")
    return policy if policy and policy["enabled"] else None


def classify(policy, apple, decision, window, tick, now, last_block):
    """Observe only new BUY permissions. Any first fill clears the last APPLE veto."""
    meta = decision.telemetry
    rule = meta.get("matched_entry_rule_id")
    if not decision.allowed:
        if rule == apple["apple_target"] and decision.reason.startswith("AVOID_RULE_BLOCK:"):
            last_block = now
        return None, last_block
    if rule in policy["priority_rules"]:
        return "A", last_block
    if rule in policy["reduced_rules"]:
        return "C", last_block
    if rule != apple["apple_target"]:
        return "B", last_block

    blocked = last_block is not None and now - last_block <= timedelta(seconds=policy["apple_window_seconds"])
    meta["zone_recent_apple_block"] = blocked
    atr = meta.get("entry_atr")
    if (blocked or window is None or window.last != now or not window.quotes or atr is None
            or not isfinite(atr) or atr <= 0):
        return "C", last_block
    recent = window.apple_entry_metrics(rule, None, atr)
    move = recent["apple_last_30s_move_points"]
    if recent["apple_last_30s_status"] != "READY" or move is None or not isfinite(move):
        return "C", last_block
    progress = round(move, 8) / atr
    meta["zone_move_30s_atr"] = progress
    if not 0 <= progress < policy["apple_move_atr_max"]:
        return "C", last_block
    # Reuse the synchronous E1 measurement if protection is enabled. Never
    # wait for (or depend on) the optional warning / telemetry worker.
    metrics = meta.get("apple_protection")
    if metrics is None:
        metrics = observation_metrics(measure(window, tick, meta, apple))
    efficiency = metrics.get("recovery_efficiency_180s")
    meta["zone_efficiency_180s"] = efficiency
    if (metrics.get("recovery_efficiency_180s_status") == "ok" and efficiency is not None
            and isfinite(efficiency) and efficiency >= policy["apple_efficiency_min"]):
        return "A", last_block
    return "B", last_block


def size(policy, *, zone, first, unit, entry, adverse, rates, available, ordinary,
         per_trade, daily, opening_limit, upper, apple_c_fraction=None):
    """Return an absolute ceiling. Rechecking it never halves an already sized BUY."""
    if zone not in ("A", "B", "C"):
        raise ValueError("Unknown entry sizing zone")
    cash = min(available, ordinary)
    budget = min(per_trade, daily) if per_trade is not None else daily

    def fit(money, risk):
        return affordable_lots(min(upper, int(money // (entry * unit))), unit, entry,
                               adverse, rates, cash=money, risk_budget=risk)

    normal = lots = fit(cash, budget)
    if first:
        zone = "FIRST"
    elif zone == "A" and policy["special_reserve"]:
        cash = min(available, ordinary + Decimal(str(policy["special_reserve"])))
        lots = fit(cash, budget)
    elif zone == "C":
        budget = min(budget, opening_limit)
        fraction = policy["zone_c_fraction"] if apple_c_fraction is None else apple_c_fraction
        target = int(normal * Decimal(str(fraction)))
        lots = min(target, fit(cash, budget)) if target else 0
    quantity = lots * unit
    fees = round_trip_cost(quantity, entry, adverse, rates)
    return dict(zone=zone, ordinary_lots=normal, zone_lots=lots, zone_cash=float(cash),
                zone_risk_budget=float(budget), zone_risk_basis=float(ordinary),
                zone_estimated_loss=float((entry - adverse) * quantity + fees),
                zone_reserve_used=float(max(0, entry * quantity + fees - ordinary)))
