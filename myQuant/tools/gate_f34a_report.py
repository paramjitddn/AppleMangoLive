"""Paired whole-session evidence plus an explicitly separate 163-entry study ledger."""
from collections import defaultdict
import csv
from math import fsum
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools.gate_f34a_rules import BASE, CASES, PARENT, f1


def summary(rows):
    return dict(trades=len(rows), gross_wins=fsum(max(0,p["points"]) for p in rows),
                gross_losses=fsum(min(0,p["points"]) for p in rows),
                gross_points=fsum(p["points"] for p in rows),
                material_losses=sum(p["material_loss"] for p in rows),
                material_loss_points=-fsum(p["points"] for p in rows if p["material_loss"]),
                **{k:sum(p[k] for p in rows) for k in ("slow_tp2","fast_tp2","profitable_cts2")})


def positions(data, n, common):
    by_id = defaultdict(list)
    for leg in data["exit_legs"]:
        by_id[leg["position_id"]].append(leg)
    rows = f1.e1.summaries(dict(entry_sizing=[dict(e, **common) for e in data["entry_sizing"]],
                               exit_legs=[dict(r, recording=n) for r in data["exit_legs"]],
                               sessions=[]))["position_points"]
    for p in rows:
        legs = by_id[p["position_id"]]
        # Equal-leg gross points for the research comparison. Keep the
        # actual quantity-weighted gross and after-cost results alongside.
        points = fsum(x["exit_price"]-p["entry_price"] for x in legs)/len(legs)
        p.update(points=round(points,8), fast_tp2=p["tp2"] and not p["slow_tp2"],
                 profitable_cts2=p["final_reason"]=="CTS2" and p["net_pnl"]>0,
                 fees=fsum(x["fees"] for x in legs), gross_pnl=fsum(x["gross_pnl"] for x in legs),
                 high_quality_apple=p["entry_rule"]==f1.e1.APPLE and p["zone"]=="A")
    return rows


def preservation(case, ledger, full, positions):
    """Track the same historical trades. Added winners cannot offset a missing one."""
    indexed = {(p["record"], p["entry_tick"]):p for p in positions}
    for group in ("all_parent", "positive_180s_30s"):
        group_rows = [r for r in ledger if group == "all_parent" or
                      ((r["move180"] or 0)>0 and (r["move30"] or 0)>0)]
        result = dict(policy=case, cohort=group, original=len(group_rows),
                      historical_only=sum(r["record"] not in full for r in group_rows))
        for outcome, metric in (("slow","slow_tp2"), ("cts2","profitable_cts2"), ("mat","material_loss")):
            rows = [r for r in group_rows if r["outcome"] == outcome]
            carried = sum(r["record"] not in full for r in rows)
            matched = [indexed.get((r["record"],r["engine_tick"])) for r in rows if r["record"] in full]
            same = sum(bool(p and p[metric]) for p in matched)
            result.update({metric+"_original":len(rows), metric+"_historical_only":carried,
                           metric+"_matched":same, metric+"_missing_or_changed":len(matched)-same})
        yield result


def tables(results, plan):
    out = defaultdict(list)
    active = {r["record"] for r in plan["ledger"] if r["signal"]}
    full = {s["record"] for s in plan["sources"]}
    for case, sessions in results.items():
        for n,(origin,data) in sessions.items():
            src = plan["sources"][n-1]
            s, = data["sessions"]
            rec = src["record"]
            common = dict(recording=n, record=rec, source_file=s["source_file"], side=src["side"],
                          policy=case, origin=origin, affected=rec in active)
            rows = positions(data, n, common)
            out["positions"].extend(rows)
            peak = cum = drawdown = 0.
            for leg in data["exit_legs"]:
                cum += leg["net_pnl"]
                peak = max(cum,peak)
                drawdown = max(drawdown,peak-cum)
                out["exit_legs"].append(dict(leg,**common))
            out["sessions"].append(dict(dict(s,**common), realized_drawdown=drawdown,
                archive_origin=origin==BASE and src["source"]=="E1", **summary(rows)))
            decisions = {d["entry_decision_id"]:d for d in data["decisions"]}
            for r in data["parent_decisions"]:
                d = decisions[r["entry_decision_id"]]
                out["parent_actions"].append(dict(dict(r,**common), reason=d["reason"],
                                                  executed=d["executed"]))
        all_rows = out["positions"]
        actual = [p for p in all_rows if p["policy"]==case]
        for scope, selected in (("full_sessions",actual), ("affected_sessions",[p for p in actual if p["affected"]]),
                                ("F1_176",[p for p in actual if p["record"].startswith("E")])):
            out["overall"].append(dict(policy=case, scope=scope, **summary(selected),
                net_pnl=fsum(p["net_pnl"] for p in selected), fees=fsum(p["fees"] for p in selected),
                worst_trade=min((p["net_pnl"] for p in selected), default=0)))
        # Older GUI and supplementary sessions outside F1 and the six
        # affected files contribute only historical PARENT observations.
        study = [p for p in actual if not p["first_trade"] and p["entry_rule"]==PARENT]
        out["parent_preservation"].extend(preservation(case, plan["ledger"], full, study))
        for r in plan["ledger"]:
            if r["record"] not in full:
                study.append(dict(points=r["historical_points"], material_loss=r["outcome"]=="mat",
                    slow_tp2=r["outcome"]=="slow", fast_tp2=r["outcome"]=="fast",
                    profitable_cts2=r["outcome"]=="cts2"))
        out["parent_study"].append(dict(policy=case, **summary(study)))
        if case == BASE:
            baseline = actual
            if len(study)!=len(plan["ledger"]):
                raise ValueError("Missing baseline PARENT evidence")
            continue
        left, right = map(f1.report.position_index,(baseline,actual))
        groups = defaultdict(list)
        for pair in f1.report.match(baseline, actual, BASE, case):
            key = tuple(pair[k] for k in ("recording","entry_tick","entry_rule","entry_price"))
            before, after = left.get(key,{}), right.get(key,{})
            pair["record"] = (before or after)["record"]
            for field in ("points","fast_tp2","profitable_cts2"):
                pair["before_"+field], pair["after_"+field] = before.get(field), after.get(field)
            pair["delta_points"] = after.get("points",0)-before.get("points",0)
            groups[pair["recording"]].append(pair)
            out["matched_positions"].append(pair)
            if pair["status"] in ("added","missing"):
                out["replacement_entries"].append(pair)
        for n,(_,data) in sessions.items():
            ref, cur = results[BASE][n][1]["sessions"][0], data["sessions"][0]
            x = groups[n]
            delta = cur["net_pnl"]-ref["net_pnl"]
            f1.require_equal(fsum(r["delta_net_pnl"] for r in x),delta,"Paired session P&L")
            counter = {}
            for k in ("slow_tp2","fast_tp2","profitable_cts2","material_loss"):
                counter[k+"_lost"] = sum(bool(r["before_"+k] and not r["after_"+k]) for r in x)
                counter[k+"_added"] = sum(bool(r["after_"+k] and not r["before_"+k]) for r in x)
            out["paired_sessions"].append(dict(policy=case,record=plan["sources"][n-1]["record"],
                delta_net_pnl=delta, delta_points=fsum(r["delta_points"] for r in x),
                delta_fees=cur["fees"]-ref["fees"], **counter,
                removed=sum(r["status"]=="missing" for r in x),
                resized=sum(r["status"]=="resized" for r in x),
                added=sum(r["status"]=="added" for r in x),
                replacement_points=fsum(r["after_points"] for r in x if r["status"]=="added"),
                sacrificed_points=fsum(max(0,r["before_points"]) for r in x if r["status"]=="missing"),
                avoided_loss_points=-fsum(min(0,r["before_points"]) for r in x if r["status"]=="missing")))
        compared = [r for r in out["paired_sessions"] if r["policy"]==case]
        out["comparison"].append(dict(policy=case, **{k:fsum(r[k] for r in compared)
            for k in compared[0] if k not in ("record","policy")}))
    return out


def package(root, results, plan, name):
    if tuple(results)!=CASES or any(len(v)!=len(plan["sources"]) for v in results.values()):
        raise ValueError("Incomplete case comparison")
    target = root/name
    tmp = target.with_suffix(".tmp")
    folder = root/"Analysis"
    folder.mkdir(exist_ok=True)
    outputs = tables(results,plan)
    outputs.setdefault("replacement_entries",[])
    with ZipFile(tmp, "w", ZIP_DEFLATED) as z:
        z.write(root/"plan.json","plan.json")
        for key, rows in outputs.items():
            path = folder/(key+".csv")
            fields = list(dict.fromkeys(k for row in rows for k in row)) or ["record","policy","status"]
            with path.open("w",encoding="utf-8-sig",newline="") as file:
                writer = csv.DictWriter(file, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            z.write(path, "Analysis/"+path.name)
    tmp.replace(target)
    print(f"Share this file: {target}",flush=True)
