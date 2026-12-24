"""Settled F38 paths. Match the same winners and separate later replacement entries."""
from collections import defaultdict
import csv
from math import fsum
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools.gate_f38c_rules import BASE, A, B, C, CASES, f1, action
from myQuant.tools.gate_f37c_report import comparison
from myQuant.tools.gate_f36c import gate


def scopes(rows):
    yield "all", rows
    yield "original_176", [r for r in rows if r["record"].startswith("E")]
    yield "supplementary", [r for r in rows if not r["record"].startswith("E")]
    for group in ("parent","apple","other"):
        yield group, [r for r in rows if r["baseline_group"]==group]


def tables(results, plan):
    expected = set(range(1,len(plan["sources"])+1))
    if tuple(results) != CASES or any(set(sessions)!=expected for sessions in results.values()):
        raise ValueError("Incomplete F3.8C comparison")
    out = defaultdict(list)
    indices = {}
    for case, sessions in results.items():
        positions = []
        for n,(origin,data,rows) in sessions.items():
            s, = data["sessions"]
            src = plan["sources"][n-1]
            common = dict(policy=case, origin=origin, recording=n, record=src["record"],
                          side=src["side"],source_file=s["source_file"])
            entries = gate.report.positions(data,n,common)
            by_id = {r["entry_decision_id"]:r for r in rows}
            paths = defaultdict(list)
            peak = realized = drawdown = 0.
            for leg in data["exit_legs"]:
                paths[leg["position_id"]].append((leg["exit_time"],leg["exit_price"],leg["exit_reason"]))
                realized += leg["net_pnl"]
                peak = max(peak,realized)
                drawdown = max(drawdown,peak-realized)
                out["exit_legs"].append(dict(leg,**common))
            for row in rows:
                if action(case,row["group"]) != row["action"]:
                    raise ValueError("Shared evidence requires a different intervention")
                if row["group"]:
                    nxt = next((p for p in entries if p["entry_tick"] > row["engine_tick"]),{})
                    out["interventions"].append(dict(row,**common,next_entry_tick=nxt.get("entry_tick"),
                        next_entry_rule=nxt.get("entry_rule"), next_entry_time=nxt.get("entry_time"),
                        next_net_pnl=nxt.get("net_pnl"), next_points=nxt.get("points")))
            for e in entries:
                row = by_id.get(e["entry_decision_id"],{})
                e.update(signal=row.get("group") or "other", fraction=row.get("fraction"),
                         exit_path=tuple(paths[e["position_id"]]))
            positions.extend(entries)
            out["sessions"].append(dict(s,**common, actual_replay=origin==case, realized_drawdown=drawdown,
                peak_estimated_loss=max((r["sizing_loss"] for r in entries),default=0),
                minimum_headroom=min((r["zone_risk_budget"]-r["sizing_loss"] for r in entries),default=None)))
        idx = indices[case] = f1.report.position_index(positions)
        for key, p in idx.items():
            p["baseline_group"] = indices[BASE].get(key,{}).get("signal","other")
        out["positions"].extend(positions)
        for scope, group in scopes(positions):
            out["overall"].append(dict(policy=case,scope=scope,**gate.report.summary(group),
                material_loss_inr=-fsum(r["net_pnl"] for r in group if r["material_loss"]),
                lots=sum(r["final_lots"] for r in group), net_losses=sum(r["net_pnl"]<0 for r in group),
                net_pnl=fsum(r["net_pnl"] for r in group),fees=fsum(r["fees"] for r in group),
                premium_turnover=fsum(r["premium"] for r in group),
                estimated_risk_sum=fsum(r["sizing_loss"] for r in group),
                peak_estimated_loss=max((r["sizing_loss"] for r in group),default=0),
                worst_trade=min((r["net_pnl"] for r in group),default=None)))
    for left,right in ((BASE,A),(BASE,B),(BASE,C),(A,B),(A,C),(B,C)):
        a,b = indices[left],indices[right]
        pairs = f1.report.match(a.values(),b.values(),left,right)
        grouped = defaultdict(list)
        for r in pairs:
            key = tuple(r[k] for k in ("recording","entry_tick","entry_rule","entry_price"))
            first,last = a.get(key,{}),b.get(key,{})
            r.update(record=(first or last)["record"],
                     baseline_group=indices[BASE].get(key,{}).get("signal","other"),
                     changed_exit=bool(first and last and first["exit_path"] != last["exit_path"]))
            for k in ("points","fast_tp2","profitable_cts2","premium","sizing_loss"):
                r["before_"+k], r["after_"+k] = first.get(k),last.get(k)
            for k in ("points","premium","sizing_loss","zone_reserve_used"):
                r["delta_"+k] = last.get(k,0)-first.get(k,0)
            grouped[r["recording"]].append(r)
            if r["status"] in ("added","missing"):
                out["replacement_entries"].append(r)
        out["matched_positions"].extend(pairs)
        for n,src in enumerate(plan["sources"],1):
            runs = [results[c][n][1] for c in (left,right)]
            change = runs[1]["sessions"][0]["net_pnl"]-runs[0]["sessions"][0]["net_pnl"]
            rows = grouped[n]
            f1.require_equal(fsum(r["delta_net_pnl"] for r in rows),change,"Paired session net")
            def funnel(data):
                return [tuple(d[k] for k in ("engine_tick","timestamp","entry_rule","allowed","executed","reason"))
                        for d in data["decisions"]]
            out["paired_sessions"].append(dict(reference=left,policy=right,record=src["record"],
                delta_net_pnl=change, same_decisions=funnel(runs[0])==funnel(runs[1]),
                changed_exits=sum(r["changed_exit"] for r in rows),
                resized=sum(r["status"]=="resized" for r in rows)))
        for scope, group in scopes(pairs):
            info = comparison(left,right,scope,group)
            for side in ("before","after"):
                losses = [r for r in group if r[side+"_material_loss"]]
                info[side+"_material_loss_points"] = -fsum(r[side+"_points"] for r in losses)
                info[side+"_material_loss_inr"] = -fsum(r[side+"_net_pnl"] for r in losses)
            info["material_points_saved"] = info["before_material_loss_points"]-info["after_material_loss_points"]
            info["positive_points_removed"] = fsum(max(0,r["before_points"]) for r in group if r["status"]=="missing")
            info["added_points"] = fsum(r["after_points"] for r in group if r["status"]=="added")
            out["comparison"].append(info)
    out.setdefault("replacement_entries",[])
    return out


def package(root,results,plan,name):
    output = tables(results,plan)
    folder = root/"Analysis"
    folder.mkdir(exist_ok=True)
    target = root/name
    tmp = target.with_suffix(".tmp")
    with ZipFile(tmp,"w",ZIP_DEFLATED) as z:
        z.write(root/"plan.json","plan.json")
        for key,rows in output.items():
            path = folder/(key+".csv")
            fields = list(dict.fromkeys(k for r in (rows or output["matched_positions"]) for k in r))
            with path.open("w",encoding="utf-8-sig",newline="") as stream:
                writer = csv.DictWriter(stream,fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            z.write(path,"Analysis/"+path.name)
    tmp.replace(target)
    print(f"Share this file: {target}",flush=True)
