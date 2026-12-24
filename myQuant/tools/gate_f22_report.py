"""Offline F2.2 comparison. Preserve actual workbook provenance for reused results."""
from collections import defaultdict
import csv
from math import fsum
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools import gate_f1 as f1, gate_f22_rules as rules
from myQuant.tools.gate_f22_rules import BASE, A, B


def tables_for(policy, records):
    tables = defaultdict(list)
    for n, (origin, data) in records.items():
        s, = data["sessions"]
        common = dict(recording=n, side=s["side"], source_file=s["source_file"], policy=policy, origin=origin)
        for name, rows in data.items():
            tables[name].extend(dict(r, **common) for r in rows)
        cum = peak = dd = 0.
        for leg in data["exit_legs"]:
            cum += leg["net_pnl"]
            peak = max(peak, cum)
            dd = max(dd, peak-cum)
        tables["sessions"][-1].update(realized_drawdown=dd)
    positions = f1.e1.summaries(tables)["position_points"]
    index = {(p["recording"], p["entry_decision_id"]):p for p in positions}
    decisions = {(d["recording"], d["entry_decision_id"]):d for d in tables["decisions"]}
    for p in positions:
        p.update(high_quality_apple=p["zone"] == "A" and p["entry_rule"] == f1.e1.APPLE,
                 gross_pnl=p["gross_points"]*p["quantity"], fees=p["fee_points"]*p["quantity"],
                 cohort=None, action="unchanged")
    for row in tables["apple_decisions"]:
        key = row["recording"], row["entry_decision_id"]
        d, p = decisions[key], index.get(key)
        change = rules.action(policy, row["cohort"])
        row.update(action=change, executed=bool(p), reason=d["reason"], timestamp=d["timestamp"])
        if p:
            p.update(cohort=row["cohort"], action=change)
        later = next((x for x in positions if x["recording"] == key[0] and
                      x["entry_tick"] > row["engine_tick"]), None) if change == "veto" else None
        for field in ("entry_tick", "entry_rule", "entry_time", "net_points", "net_pnl", "slow_tp2"):
            row["next_"+field] = later[field] if later else None
    tables["position_points"] = positions
    return tables


def comparisons(cases):
    out = defaultdict(list)
    for case, table in cases.items():
        for side in ("ALL", "CE", "PE"):
            positions = [p for p in table["position_points"] if side == "ALL" or side == p["side"]]
            sessions = [s for s in table["sessions"] if side == "ALL" or side == s["side"]]
            if sessions:
                out["overall"].append(dict(policy=case, side=side, recordings=len(sessions),
                    replays=sum(s["origin"] == case and case != BASE for s in sessions),
                    worst_session=min(s["net_pnl"] for s in sessions),
                    worst_realized_drawdown=max(s["realized_drawdown"] for s in sessions),
                    daily_pauses=sum(bool(s["daily_paused"]) for s in sessions),
                    **f1.report.performance(positions)))
            for cohort in ("absent", "intermittent", "persistent", "higher_efficiency", "missing"):
                rows = [p for p in positions if p["cohort"] == cohort]
                out["cohorts"].append(dict(policy=case, side=side, cohort=cohort, **f1.report.performance(rows)))
    for left, right in ((BASE, A), (BASE, B), (A, B)):
        before, after = cases[left], cases[right]
        pairs = f1.report.match(before["position_points"], after["position_points"], left, right)
        out["matched_positions"].extend(pairs)
        out["replacement_entries"].extend(r for r in pairs if r["status"] in ("added","missing"))
        for s, t in zip(before["sessions"], after["sessions"], strict=True):
            delta = t["net_pnl"]-s["net_pnl"]
            local = [r for r in pairs if r["recording"] == s["recording"]]
            f1.require_equal(fsum(r["delta_net_pnl"] for r in local), delta, "session comparison")
            out["paired_sessions"].append(dict(reference=left, policy=right, recording=s["recording"],
                source_file=s["source_file"], side=s["side"], origin=t["origin"], delta_net_pnl=delta,
                delta_net_points=fsum(r["delta_net_points"] for r in local),
                before_drawdown=s["realized_drawdown"], after_drawdown=t["realized_drawdown"]))
        for side in ("ALL","CE","PE"):
            group = [r for r in pairs if side == "ALL" or side == r["side"]]
            missing = [r for r in group if r["status"] == "missing"]
            added = [r for r in group if r["status"] == "added"]
            out["comparison"].append(dict(reference=left, policy=right, side=side,
                missing=len(missing), added=len(added), resized=sum(r["status"]=="resized" for r in group),
                avoided_net_loss_points=-fsum(min(0,r["before_net_points"]) for r in missing),
                sacrificed_net_win_points=fsum(max(0,r["before_net_points"]) for r in missing),
                added_net_points=fsum(r["after_net_points"] for r in added),
                delta_net_points=fsum(r["delta_net_points"] for r in group),
                delta_net_pnl=fsum(r["delta_net_pnl"] for r in group),
                delta_fees=fsum(r["delta_fees"] for r in group),
                material_removed=sum(bool(r["before_material_loss"] and not r["after_material_loss"]) for r in group),
                material_added=sum(bool(r["after_material_loss"] and not r["before_material_loss"]) for r in group),
                slow_retained=sum(r["slow_retained"] for r in group),
                slow_lost=sum(bool(r["before_slow_tp2"] and not r["after_slow_tp2"]) for r in group),
                slow_gained=sum(bool(r["after_slow_tp2"] and not r["before_slow_tp2"]) for r in group)))
    return out


def package(root, results, archive):
    target = root/archive
    temporary = target.with_suffix(".tmp")
    with ZipFile(temporary, "w", ZIP_DEFLATED) as bundle:
        bundle.write(root/"plan.json", "plan.json")

        def save(folder, tables):
            folder.mkdir(parents=True, exist_ok=True)
            for name, rows in tables.items():
                path = folder/(name+".csv")
                fields = list(dict.fromkeys(k for row in rows for k in row)) or ["recording", "policy"]
                with path.open("w", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(rows)
                bundle.write(path, path.relative_to(root).as_posix())

        cases = {}
        for policy, records in results.items():
            tables = tables_for(policy, records)
            save(root/policy/"Analysis", tables)
            cases[policy] = {key: tables[key] for key in ("sessions", "position_points")}
        save(root/"comparison", comparisons(cases))
    temporary.replace(target)
    print(f"Share this file: {target}")
