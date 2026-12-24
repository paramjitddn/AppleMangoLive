"""Settled comparisons and quote-based open risk. Never called by the strategy."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
import csv
from datetime import datetime
from itertools import combinations
from math import fsum
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.core.transaction_costs import order_costs
from myQuant.tools import gate_f22 as old, gate_f23b_rules as rules
from myQuant.tools.gate_f23b_rules import BASE, F2B, A, B, CASES, micros


def exposure(data, times, prices):
    """Mark a hypothetical close at each recorded price, including one closing order."""
    import numpy as np

    session, = data["sessions"]
    sales = defaultdict(list)
    for leg in data["exit_legs"]:
        sales[leg["position_id"]].append(leg)
    closed = peak = drawdown = below_open = 0.
    positions = {}
    for e in data["entry_sizing"]:
        i = e["entry_tick"] - 1
        price, remaining = e["entry_price"], e["quantity"]
        if times[i] != micros(datetime.fromisoformat(e["entry_time"])) or prices[i] != price:
            raise ValueError("Entry and market evidence differ")
        pnl = -order_costs(price*remaining, session, is_buy=True)["total_costs"]
        for j, leg in enumerate(sales[e["position_id"]]):
            stamp = micros(datetime.fromisoformat(leg["exit_time"]))
            lo, hi = max(i, bisect_left(times, stamp)), bisect_right(times, stamp)
            end = next((k for k in range(lo, hi) if abs(prices[k]-leg["exit_price"]) < 1e-6), None)
            if end is None:
                raise ValueError(f"Unmatched exit quote for {e['position_id']}")
            segment = prices[i:end+1]
            # F1 uses fixed brokerage. Closing fees are affine in positive turnover.
            if session["commission_percent"] or segment.min() <= 0:
                raise ValueError("Unexpected fee or premium model")
            one = order_costs(remaining, session, is_buy=False)["total_costs"]
            slope = order_costs(2*remaining, session, is_buy=False)["total_costs"] - one
            marks = pnl + (segment-price)*remaining - (one+slope*(segment-1))
            if not j:
                positions[e["position_id"]] = dict(adverse_points=price-float(segment.min()),
                    estimated_loss_before_first_sale=max(0., -float(marks.min())))
            equity = closed + marks
            drawdown = max(drawdown, float((np.maximum(peak, np.maximum.accumulate(equity))-equity).max()))
            peak = max(peak, float(equity.max()))
            below_open = max(below_open, -float(equity.min()))
            qty = leg["quantity"]
            pnl += (leg["exit_price"]-price)*qty - order_costs(
                leg["exit_price"]*qty, session, is_buy=False)["total_costs"]
            remaining -= qty
            i = end
        if remaining:
            raise ValueError("Unsettled position")
        closed += pnl
    old.require_equal(closed, session["net_pnl"], "Marked session settlement")
    return dict(marked_drawdown=drawdown, worst_loss_from_start=below_open), positions


def risk_by_origin(plan, results):
    # Load each file once. Identical paths share the same post-run measurements.
    evidence = {}
    for n, src in enumerate(plan["sources"], 1):
        times, prices, _ = rules.quotes(src)
        for case in CASES:
            origin, data = results[case][n]
            if (n, origin) not in evidence:
                evidence[n, origin] = exposure(data, times, prices)
    return evidence


def tables(case, records, spec, evidence):
    result = old.report.tables_for(case, records)
    for s in result["sessions"]:
        s.update(evidence[s["recording"], s["origin"]][0])
        s["fresh_replay"] = case in (A, B) and s["origin"] == case
    index = {}
    for p in result["position_points"]:
        p.update(evidence[p["recording"], p["origin"]][1][p["position_id"]])
        index[p["recording"], p["entry_decision_id"]] = p
    for r in result["apple_decisions"]:
        p = index.get((r["recording"], r["entry_decision_id"]))
        selected = rules.fraction(case, r, spec)
        action = {None: "veto", .25: "quarter", .75: "raise"}.get(selected, "unchanged")
        if case == B and r.get("exhaustion"):
            action = "retain_half"
        if r["cohort"] in ("ordinary", "higher_efficiency", "missing") and (not p or p["zone"] != "C"):
            selected = None
        r.update(action=action, applied_fraction=selected)
        if p:
            p.update({k:r.get(k) for k in ("applied_fraction", "action", "exhaustion",
                      "earlier_up_median", "earlier_atr_median", "decision_atr", "atr_ratio")})
    return result


def comparisons(cases):
    out = defaultdict(list, replacement_entries=[])
    for case, table in cases.items():
        for side in ("ALL", "CE", "PE"):
            sessions = [s for s in table["sessions"] if side in ("ALL", s["side"])]
            if not sessions:
                continue
            positions = [p for p in table["position_points"] if side in ("ALL", p["side"])]
            out["overall"].append(dict(policy=case, side=side, recordings=len(sessions),
                fresh_replays=sum(s["fresh_replay"] for s in sessions),
                worst_session=min(s["net_pnl"] for s in sessions),
                worst_realized_drawdown=max(s["realized_drawdown"] for s in sessions),
                worst_marked_drawdown=max(s["marked_drawdown"] for s in sessions),
                worst_loss_from_start=max(s["worst_loss_from_start"] for s in sessions),
                daily_pauses=sum(bool(s["daily_paused"]) for s in sessions),
                **old.f1.report.performance(positions)))
            groups = defaultdict(list)
            for p in positions:
                if p["cohort"]:
                    groups[p["cohort"], p.get("exhaustion")].append(p)
            for (group, flag), rows in groups.items():
                out["cohorts"].append(dict(policy=case, side=side, cohort=group, exhaustion=flag,
                    total_budgeted_loss=fsum(p["sizing_loss"] for p in rows),
                    **old.f1.report.performance(rows)))
    for left, right in combinations(CASES, 2):
        before, after = cases[left], cases[right]
        pairs = old.f1.report.match(before["position_points"], after["position_points"], left, right)
        out["matched_positions"].extend(pairs)
        by_session = defaultdict(list)
        for r in pairs:
            by_session[r["recording"]].append(r)
            if r["status"] in ("missing", "added"):
                out["replacement_entries"].append(r)
        for s, t in zip(before["sessions"], after["sessions"], strict=True):
            local = by_session[s["recording"]]
            diff = t["net_pnl"]-s["net_pnl"]
            old.require_equal(fsum(r["delta_net_pnl"] for r in local), diff, "Session comparison")
            out["paired_sessions"].append(dict(reference=left, policy=right, recording=s["recording"],
                side=s["side"], source_file=s["source_file"], origin=t["origin"],
                delta_net_pnl=diff, delta_net_points=fsum(r["delta_net_points"] for r in local),
                before_drawdown=s["realized_drawdown"], after_drawdown=t["realized_drawdown"],
                before_marked=s["marked_drawdown"], after_marked=t["marked_drawdown"],
                before_below_open=s["worst_loss_from_start"], after_below_open=t["worst_loss_from_start"]))
        for side in ("ALL", "CE", "PE"):
            group = [p for p in pairs if side in ("ALL", p["side"])]
            removed = [p for p in group if p["status"] == "missing"]
            added = [p for p in group if p["status"] == "added"]
            out["comparison"].append(dict(reference=left, policy=right, side=side,
                missing=len(removed), added=len(added), resized=sum(p["status"]=="resized" for p in group),
                avoided_net_loss_points=-fsum(min(0,p["before_net_points"]) for p in removed),
                sacrificed_net_win_points=fsum(max(0,p["before_net_points"]) for p in removed),
                added_net_points=fsum(p["after_net_points"] for p in added),
                delta_net_points=fsum(p["delta_net_points"] for p in group),
                delta_net_pnl=fsum(p["delta_net_pnl"] for p in group),
                delta_fees=fsum(p["delta_fees"] for p in group),
                material_removed=sum(bool(p["before_material_loss"] and not p["after_material_loss"]) for p in group),
                material_added=sum(bool(p["after_material_loss"] and not p["before_material_loss"]) for p in group),
                slow_retained=sum(p["slow_retained"] for p in group),
                slow_lost=sum(bool(p["before_slow_tp2"] and not p["after_slow_tp2"]) for p in group),
                slow_gained=sum(bool(p["after_slow_tp2"] and not p["before_slow_tp2"]) for p in group)))
    return out


def package(root, results, plan, archive):
    evidence = risk_by_origin(plan, results)
    target = root/archive
    temporary = target.with_suffix(".tmp")
    with ZipFile(temporary, "w", ZIP_DEFLATED) as bundle:
        bundle.write(root/"plan.json", "plan.json")

        def save(folder, contents):
            folder.mkdir(parents=True, exist_ok=True)
            for name, rows in contents.items():
                path = folder/(name+".csv")
                fields = list(dict.fromkeys(k for row in rows for k in row)) or ["reference", "policy", "recording"]
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(rows)
                bundle.write(path, path.relative_to(root).as_posix())

        cases = {}
        for case in CASES:
            data = tables(case, results[case], plan["parameters"], evidence)
            save(root/case/"Analysis", data)
            cases[case] = {k:data[k] for k in ("sessions", "position_points")}
        save(root/"comparison", comparisons(cases))
    temporary.replace(target)
    print(f"Share this file: {target}")
