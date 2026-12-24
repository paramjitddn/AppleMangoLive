"""Gate F3.7C. Separate original APPLE candidates from downstream changes."""
from collections import defaultdict
import csv
from math import fsum
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools.gate_f37c_rules import BASE, A, B, C, CASES, f1, fraction, prior


def bucket(row):
    if not row or not row["eligible"]:
        return "other"
    return "restricted" if row["weak"] else row["cohort"]


def comparison(left, right, scope, pairs):
    def total(k):
        return fsum(r["delta_"+k] for r in pairs)
    lots, net, premium, risk = (total(k) for k in ("final_lots","net_pnl","premium","sizing_loss"))
    result = dict(reference=left, policy=right, scope=scope, positions=len(pairs),
                  resized=sum(r["status"]=="resized" for r in pairs),
                  added=sum(r["status"]=="added" for r in pairs),
                  missing=sum(r["status"]=="missing" for r in pairs),
                  changed_exits=sum(r["changed_exit"] for r in pairs),
                  delta_net_pnl=net, delta_lots=lots, delta_premium=premium, delta_sizing_loss=risk,
                  delta_equal_leg_points=total("points"), delta_weighted_points=total("gross_points"),
                  delta_net_points=total("net_points"), delta_fees=total("fees"),
                  delta_reserve=total("zone_reserve_used"),
                  net_per_extra_lot=net/lots if lots>0 else None,
                  net_per_lakh_added_premium=100000*net/premium if premium>0 else None,
                  net_per_10k_added_risk=10000*net/risk if risk>0 else None,
                  negative_deltas=sum(r["delta_net_pnl"] < -1e-5 for r in pairs),
                  net_sacrificed=-fsum(min(0,r["delta_net_pnl"]) for r in pairs))
    for k in ("slow_tp2","fast_tp2","profitable_cts2","material_loss"):
        old = [r for r in pairs if r["before_"+k]]
        kept = [r for r in old if r["after_"+k]]
        result[k+"_original"] = len(old)
        result[k+"_retained"] = len(kept)
        result[k+"_enlarged"] = sum(r["delta_final_lots"]>0 for r in kept)
        result[k+"_new"] = sum(bool(r["after_"+k] and not r["before_"+k]) for r in pairs)
    return result


def tables(results, plan):
    expected = set(range(1,len(plan["sources"])+1))
    if tuple(results) != CASES or any(set(sessions)!=expected for sessions in results.values()):
        raise ValueError("Incomplete F3.7C comparison")
    out = defaultdict(list)
    indices = {}
    for case, sessions in results.items():
        positions = []
        for n,(origin,data,rows) in sessions.items():
            s, = data["sessions"]
            src = plan["sources"][n-1]
            common = dict(policy=case, origin=origin, recording=n, record=src["record"],
                          side=src["side"],source_file=s["source_file"])
            entries = prior.gate.report.positions(data,n,common)
            by_id = {r["entry_decision_id"]:r for r in rows}
            paths = defaultdict(list)
            peak = realized = drawdown = 0.
            for leg in data["exit_legs"]:
                paths[leg["position_id"]].append((leg["exit_time"],leg["exit_price"],leg["exit_reason"]))
                realized += leg["net_pnl"]
                peak = max(peak,realized)
                drawdown = max(drawdown,peak-realized)
                out["exit_legs"].append(dict(leg,**common))
            for e in entries:
                row = by_id.get(e["entry_decision_id"])
                e.update(recovery_group=bucket(row), exit_path=tuple(paths[e["position_id"]]))
                if row:
                    if row["eligible"] and row["sizes"][case] != e["final_lots"]:
                        raise ValueError("Shared evidence has the wrong recovery allocation")
                    e["fraction"] = fraction(case,row) if e["zone"]=="C" else None
                    fields = {k:v for k,v in row.items() if k not in ("entry_price","lots","sizes","zone")}
                    out["apple_recoveries"].append(dict(e,**fields))
            positions.extend(entries)
            out["sessions"].append(dict(s,**common, actual_replay=origin==case, realized_drawdown=drawdown,
                peak_estimated_loss=max((r["sizing_loss"] for r in entries),default=0),
                minimum_headroom=min((r["zone_risk_budget"]-r["sizing_loss"] for r in entries),default=None)))
        idx = indices[case] = f1.report.position_index(positions)
        out["positions"].extend(positions)
        for scope in ("all","original_52","persistent","higher_efficiency","restricted"):
            group = [p for k,p in idx.items() if scope=="all" or
                     matches(indices[BASE].get(k,{}).get("recovery_group","other"),scope)]
            out["overall"].append(dict(policy=case,scope=scope,**prior.gate.report.summary(group),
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
                     baseline_group=indices[BASE].get(key,{}).get("recovery_group","other"),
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
        for scope in ("all","original_52","other","persistent","higher_efficiency","restricted"):
            group = [r for r in pairs if scope=="all" or matches(r["baseline_group"],scope)]
            out["comparison"].append(comparison(left,right,scope,group))
    out.setdefault("replacement_entries",[])
    return out


def matches(group,scope):
    return group!="other" if scope=="original_52" else group==scope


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
