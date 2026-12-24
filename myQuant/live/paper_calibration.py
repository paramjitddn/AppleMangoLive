"""FILE_PAPER evidence. Compute counterfactuals only after trading has finished."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from myQuant.core.transaction_costs import (
    CHARGE_KEYS, affordable_lots, decimal_rates, order_costs, round_trip_cost,
)
from myQuant.utils.time_utils import session_exit_cutoff


def file_hash(path):
    with Path(path).open("rb") as source:
        digest = sha256()
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
        return digest.hexdigest()


def _number(value):
    return Decimal(str(value))


def _session(config):
    risk = config["risk"]
    source = Path(config["data_source"]["filepath"])
    base = risk["base_sl_points"]
    reduction = risk["asl_tp1_risk_reduction_pct"]
    settings = (
        "risk_per_trade_percent", "daily_loss_limit_percent", "first_trade_lots",
        "max_lots_enabled", "max_lots", "max_lots_cap_on_loss_enabled", "max_lots_on_loss",
        "base_sl_enabled", "base_sl_points", "asl_ratchet_enabled", "asl_tp1_risk_reduction_pct",
        "active_tp_level", "cascading_cts_enabled", "use_trail_stop", "trail_activation_points",
        "trail_distance_points", *CHARGE_KEYS,
    )
    metadata = dict(
        case_id=config.get("gate_b32_case", "FILE_PAPER"),
        source_file=source.name, source_sha256=file_hash(source) if source.is_file() else None,
        starting_capital=config["capital"]["dummy_capital"],
        daily_limit=config["capital"]["dummy_capital"] * risk["daily_loss_limit_percent"] / 100,
        session_exit_cutoff=session_exit_cutoff(config["session"]).isoformat(),
        tp_points=" / ".join(map(str, risk["tp_points"])),
        tp_fractions=" / ".join(map(str, risk["tp_percents"])),
        cts_seconds=" / ".join(map(str, risk["cts_timers_seconds"])),
        tp1_allowance_points=(round(base * (1 - reduction / 100), 10)
                              if risk["asl_ratchet_enabled"] and risk["base_sl_enabled"] else None),
        **{key: risk[key] for key in settings},
    )
    if study := config.get("gate_b33"):
        metadata.update(study)
        if study["policy"] in ("conditional", "first_r0", "conditional_075"):
            # No single fixed allowance. The actual value is per sale.
            metadata["tp1_max_allowance_points"] = metadata.pop("tp1_allowance_points")
    if sizing := config.get("gate_c13"):
        metadata.update(sizing)
        metadata["sizing_distance_points"] = base + sizing["reserve_points"]
    zones = risk.get("zone_sizing")
    if zones and zones["enabled"]:
        metadata.update(zone_sizing=True, special_reserve=zones["special_reserve"],
                        zone_c_fraction=zones["zone_c_fraction"], reserve_points=zones["reserve_points"],
                        sizing_distance_points=base + zones["reserve_points"])
    return metadata


def _sizing(row, risk, rates, first, sizing=None):
    """Independent ceilings use the same charge model as plan_position_entry."""
    price = _number(row["entry_price"])
    stop = _number(row["initial_stop"] or 0)
    unit, quantity = row["lot_size"], row["quantity"]
    cash = _number(row["cash"])
    zones = risk.get("zone_sizing")
    zoned = zones and zones["enabled"]
    if zoned:
        sizing = zones
        cash = _number(row.get("zone_cash", row["cash"]))
    trade = _number(row.get("zone_risk_basis", cash)) * _number(risk["risk_per_trade_percent"]) / 100
    daily = _number(row["daily_remaining"])
    lots = quantity // unit

    adverse = max(Decimal(0), stop - _number(sizing["reserve_points"])) if sizing else stop

    def risk_lots(budget):
        upper = int(budget // ((price - adverse) * unit))
        return affordable_lots(upper, unit, price, adverse, rates, risk_budget=budget)

    ceilings = dict(
        cash=affordable_lots(int(cash // (price * unit)), unit, price, adverse if zoned else stop, rates, cash=cash),
        per_trade=risk_lots(trade) if trade else None,
        daily=risk_lots(daily),
        first_trade=risk["first_trade_lots"] if first else None,
        max_lots=risk["max_lots"] if risk["max_lots_enabled"] and risk["max_lots"] > 0 else None,
        loss_cap=risk["max_lots_on_loss"] if row["loss_cap_active"] and risk["max_lots_on_loss"] > 0 else None,
    )
    binding = [name for name, limit in ceilings.items() if limit == lots]
    if zoned and row["zone"] == "C" and row.get("zone_lots") == lots:
        binding.append("zone_c")
    # The permission engine normally echoes a size that was already capped.
    if row["permission_lots"] == lots and (not binding or (row.get("requested_lots") or 0) > lots):
        binding.append("permission")
    fees = round_trip_cost(quantity, price, stop, rates)
    extra = {}
    if sizing:
        reserved_fees = round_trip_cost(quantity, price, adverse, rates)
        loss = (price - adverse) * quantity + reserved_fees
        extra = dict(entry_tick=row["entry_tick"], reserve_points=sizing["reserve_points"],
                     sizing_exit=float(adverse), sizing_fees=float(reserved_fees), sizing_loss=float(loss),
                     daily_headroom=float(daily-loss), trade_headroom=float(trade-loss))
        if zoned:
            extra.update({k: row.get(k) for k in ("zone", "ordinary_lots", "zone_lots", "zone_risk_budget")})
            extra["zone_reserve_used"] = float(max(0, price * quantity + reserved_fees - _number(row["zone_risk_basis"])))
    return dict(
        cash_before=float(cash), daily_net_before=row["daily_net"], daily_remaining=float(daily),
        per_trade_budget=float(trade) if trade else None, first_trade=first,
        **{f"lots_by_{name}": value for name, value in ceilings.items()},
        entry_rule=row.get("entry_rule"), requested_lots=row.get("requested_lots"),
        avoid_action=row.get("avoid_action"), approved_lots=row.get("approved_lots"),
        permission_lots=row["permission_lots"], final_lots=lots,
        binding=" + ".join(binding) or "unexplained",
        premium=float(price * quantity), estimated_bsl_fees=float(fees) if row["initial_stop"] is not None else None,
        estimated_bsl_loss=float((price - stop) * quantity + fees) if row["initial_stop"] is not None else None,
        **extra,
    )


def _ratchet(row, rates):
    event = row["tp1"]
    price, sale = _number(row["entry_price"]), _number(event["price"])
    sold, left = event["sold"], event["remaining"]
    stop = _number(event["stop"]) if event["stop"] is not None else None
    gross = (sale - price) * sold
    # A TP1 and a subsequent stop are two distinct SELL orders. Count the
    # original BUY once, even though settlement allocates its fees across legs.
    fees = (order_costs(price * row["quantity"], rates, is_buy=True)["total_costs"]
            + order_costs(sale * sold, rates, is_buy=False)["total_costs"])
    remainder = None
    if stop is not None:
        remainder = (stop - price) * left
        fees += order_costs(max(stop, Decimal(0)) * left, rates, is_buy=False)["total_costs"]
    elif not left:
        remainder = Decimal(0)
    return dict(
        tp1_time=event["time"].isoformat(), tp1_price=float(sale), tp1_quantity=sold,
        remaining_quantity=left, adjusted_stop=event["stop"],
        actual_allowance_points=round(float(price - stop), 10) if stop is not None else None,
        cts2_expiry=event["expiry"].isoformat() if event["expiry"] else None,
        tp1_gross=float(gross),
        remainder_risk=max(0.0, -float(remainder)) if remainder is not None else None,
        estimated_total_fees=float(fees) if remainder is not None else None,
        estimated_net_at_stop=float(gross + remainder - fees) if remainder is not None else None,
    )


def capture_tp1_indicators(manager, position_id, generator):
    """Read the already updated indicators on the entry and TP1 ticks only."""
    row = manager.paper_entries.get(position_id)
    if row is None:
        return
    if row["entry_tick"] == manager.paper_tick_number:
        phase = "entry"
    elif row.get("tp1_tick") == manager.paper_tick_number:
        phase = "tp1"
    else:
        return
    row[f"momentum_{phase}"] = generator.get_momentum_quality()
    row[f"atr_{phase}"] = generator.get_current_atr()
    row[f"ema_fast_{phase}"] = generator.ema_fast_tracker.current_value
    row[f"ema_slow_{phase}"] = generator.ema_slow_tracker.current_value


def paper_rows(config, manager):
    risk = config["risk"]
    rates = decimal_rates(risk)
    entries, ratchets, dates = [], [], set()
    for row in manager.paper_entries.values():
        at = row["entry_time"]
        common = dict(
            case_id=config.get("gate_b32_case", "FILE_PAPER"),
            position_id=row["position_id"], entry_decision_id=row["entry_decision_id"],
            entry_time=at.isoformat(), entry_price=row["entry_price"],
            lot_size=row["lot_size"], quantity=row["quantity"], initial_stop=row["initial_stop"],
        )
        if study := config.get("gate_b33"):
            common.update(side=study["side"], policy=study["policy"],
                          entry_tick=row["entry_tick"], exit_tick=row.get("exit_tick"))
        entries.append({**common, **_sizing(row, risk, rates, at.date() not in dates, config.get("gate_c13"))})
        dates.add(at.date())
        if "tp1" in row:
            if study:
                common.update({k: row[k] for k in (
                    "tp1_tick", "seconds_to_tp1", "dip_before_tp1", "qualifies_r1",
                )})
                if study.get("study_id") == "B3.5A":
                    common["first_trade"] = entries[-1]["first_trade"]
                for phase in ("entry", "tp1"):
                    for metric in ("momentum", "atr", "ema_fast", "ema_slow"):
                        key = f"{metric}_{phase}"
                        common[key] = row.get(key)
            ratchets.append({**common, **_ratchet(row, rates)})
    return entries, ratchets


def append_paper_calibration(workbook, config, manager):
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    entries, ratchets = paper_rows(config, manager)
    for name, rows in (("Entry Sizing", entries), ("TP1 Ratchet", ratchets)):
        sheet = workbook.create_sheet(name)
        if not rows:
            sheet.append(["No accepted BUYs" if name == "Entry Sizing" else "No committed TP1 exits"])
            sheet.column_dimensions["A"].width = 32
            continue
        sheet.append(list(rows[0]))
        for row in rows:
            sheet.append(list(row.values()))
        sheet.freeze_panes = "D2"
        sheet.auto_filter.ref = sheet.dimensions
        for index, cell in enumerate(sheet[1], 1):
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="17435C")
            width = max(len(str(row[cell.value])) for row in rows)
            sheet.column_dimensions[get_column_letter(index)].width = min(46, max(12, width + 2, len(cell.value) + 5))
    return {**_session(config), "accepted_entries": len(entries), "committed_tp1": len(ratchets)}
