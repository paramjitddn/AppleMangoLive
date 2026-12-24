"""Gate F3.5C paper results. Match entries by recording, tick, rule and price."""
from collections import defaultdict
import csv
from math import fsum
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools.gate_f35c_rules import BASE, A, B, C, CASES, PARENT, f1, prior, promote


def tables(results, plan):
    if tuple(results) != CASES or any(set(rows) != set(range(1, len(plan["sources"])+1))
                                     for rows in results.values()):
        raise ValueError("Incomplete F3.5C comparison")
    out = defaultdict(list)
    indices = {}
    for case, sessions in results.items():
        positions = []
        for n, (origin, data) in sessions.items():
            source = plan["sources"][n-1]
            s, = data["sessions"]
            common = dict(policy=case, origin=origin, recording=n, record=source["record"],
                          source_file=Path(source["path"]).name, side=source["side"])
            rows = prior.gate.report.positions(data, n, common)
            positions.extend(rows)
            peak = total = drawdown = 0.
            for leg in data["exit_legs"]:
                total += leg["net_pnl"]
                peak = max(peak, total)
                drawdown = max(drawdown, peak-total)
                out["exit_legs"].append(dict(leg, **common))
            out["sessions"].append(dict(s, **common, realized_drawdown=drawdown,
                minimum_headroom=min((r["zone_risk_budget"]-r["sizing_loss"] for r in rows), default=None),
                max_estimated_loss=max((r["sizing_loss"] for r in rows), default=0)))
            decisions = {}
            for r in data["reserve_decisions"]:
                rec = dict(r, **common, top_up=promote(case, r))
                if rec["top_up"] != promote(BASE if origin not in CASES else origin, r):
                    raise ValueError("Cannot share a session with a different sizing action")
                out["parent_decisions"].append(rec)
                decisions[r["entry_decision_id"]] = rec
            for p in rows:
                if p["entry_rule"] == PARENT and not p["first_trade"]:
                    r = decisions[p["entry_decision_id"]]
                    p.update(eligible=r["funded"] > r["ordinary"], weak=r["weak"],
                             scores=r["scores"], slope_10s=r["slope"], earlier=r["earlier"],
                             recent=r["recent"], top_up=r["top_up"], funded_lots=r["funded"])
                    out["parent_positions"].append(p)
        indices[case] = f1.report.position_index(positions)
        out["positions"].extend(positions)
        for scope, group in (("session", positions), ("parent", [p for p in positions if "eligible" in p])):
            extra = [p for p in group if p.get("top_up")]
            lots = sum(p["final_lots"]-p["ordinary_lots"] for p in extra)
            out["overall"].append(dict(policy=case, scope=scope, **prior.gate.report.summary(group),
                net_pnl=fsum(p["net_pnl"] for p in group), fees=fsum(p["fees"] for p in group),
                added_parent_lots=lots, parent_top_ups=len(extra),
                parent_reserve_turnover=fsum(p["zone_reserve_used"] for p in extra),
                peak_reserve=max((p["zone_reserve_used"] for p in group), default=0),
                max_estimated_loss=max((p["sizing_loss"] for p in group), default=0),
                worst_trade=min((p["net_pnl"] for p in group), default=None)))
    for left, right in ((BASE,A), (BASE,B), (BASE,C), (A,B), (A,C), (B,C)):
        pairs = f1.report.match(indices[left].values(), indices[right].values(), left, right)
        grouped = defaultdict(list)
        for r in pairs:
            key = tuple(r[k] for k in ("recording","entry_tick","entry_rule","entry_price"))
            a, b = indices[left].get(key, {}), indices[right].get(key, {})
            first, full = indices[BASE].get(key, {}), indices[A].get(key, {})
            r.update(record=(a or b)["record"], eligible_baseline=bool(first.get("eligible")),
                     parent="eligible" in a or "eligible" in b,
                     same_as_unrestricted=bool(full and b and full["final_lots"] == b["final_lots"]),
                     delta_points=b.get("points",0)-a.get("points",0),
                     delta_risk=b.get("sizing_loss",0)-a.get("sizing_loss",0))
            for field in ("points","fast_tp2","profitable_cts2","sizing_loss","top_up"):
                r["before_"+field], r["after_"+field] = a.get(field), b.get(field)
            grouped[r["recording"]].append(r)
            out["matched_positions"].append(r)
            if r["status"] in ("added","missing"):
                out["replacement_entries"].append(r)
        for n, source in enumerate(plan["sources"],1):
            x = grouped[n]
            a, b = [results[c][n][1]["sessions"][0] for c in (left,right)]
            delta = b["net_pnl"]-a["net_pnl"]
            f1.require_equal(fsum(r["delta_net_pnl"] for r in x), delta, "Paired session net")
            out["paired_sessions"].append(dict(reference=left,policy=right,record=source["record"],
                delta_net_pnl=delta, delta_points=fsum(r["delta_points"] for r in x),
                resized=sum(r["status"]=="resized" for r in x),
                added=sum(r["status"]=="added" for r in x), missing=sum(r["status"]=="missing" for r in x),
                changed_exits=sum(r["changed_exit"] for r in x)))
        for scope, group in (("session", pairs), ("eligible_baseline", [r for r in pairs if r["eligible_baseline"]])):
            metrics = {}
            for field in ("slow_tp2","fast_tp2","profitable_cts2","material_loss"):
                original = [r for r in group if r["before_"+field]]
                retained = [r for r in original if r["after_"+field]]
                metrics[field+"_original"] = len(original)
                metrics[field+"_retained"] = len(retained)
                metrics[field+"_at_full_size"] = sum(r["same_as_unrestricted"] for r in retained)
            net = fsum(r["delta_net_pnl"] for r in group)
            lots = sum(r["delta_final_lots"] for r in group)
            out["comparison"].append(dict(reference=left, policy=right, scope=scope,
                delta_net_pnl=net, delta_lots=lots,
                net_per_added_lot=net/lots if lots>0 and left==BASE and scope=="eligible_baseline" else None,
                negative_deltas=sum(r["delta_net_pnl"] < -1e-5 for r in group),
                positive_deltas=sum(r["delta_net_pnl"] > 1e-5 for r in group),
                net_gained=fsum(max(0,r["delta_net_pnl"]) for r in group),
                net_sacrificed=-fsum(min(0,r["delta_net_pnl"]) for r in group),
                **{"delta_"+k:fsum(r["delta_"+k] for r in group)
                   for k in ("points","gross_points","net_points","gross_pnl","fees","risk")}, **metrics))
    out.setdefault("replacement_entries", [])
    return out


def package(root, results, plan, name):
    outputs = tables(results, plan)
    folder = root/"Analysis"
    folder.mkdir(exist_ok=True)
    target = root/name
    tmp = target.with_suffix(".tmp")
    with ZipFile(tmp, "w", ZIP_DEFLATED) as z:
        z.write(root/"plan.json", "plan.json")
        for key, rows in outputs.items():
            path = folder/(key+".csv")
            fields = list(dict.fromkeys(k for row in (rows or outputs["matched_positions"]) for k in row))
            with path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            z.write(path, "Analysis/"+path.name)
    tmp.replace(target)
    print(f"Share this file: {target}", flush=True)
