"""Pair five actual replays with pinned F35-C evidence and label all reuse."""
import csv
from math import fsum
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.tools import gate_f36c as g


def decision_path(data):
    return [tuple(d[k] for k in ("engine_tick","timestamp","entry_rule","allowed","executed","reason"))
            for d in data["decisions"]]


def compare(src, session, data):
    rec = src["record"]
    n = int(session["recording"])
    origin = session["origin"]
    path = (g.review.checkpoint(g.REFERENCE.parent,origin,n) if origin in g.old.CASES
            else Path(src["checkpoint"]))
    old = g.review.read(path)
    signature = old["sessions"][0].pop("evidence_sha256")
    if signature != session["evidence_sha256"] or g.review.checksum(old) != signature:
        raise ValueError(f"Changed F35-C source checkpoint {rec}")
    if decision_path(old) != decision_path(data):
        raise ValueError(f"Changed entry decisions in {rec}")

    def positions(run):
        return g.gate.report.positions(run,n,dict(recording=n,record=rec,side=src["side"],
                                                  source_file=Path(src["path"]).name))

    def exits(run, p):
        return [(leg["exit_time"],leg["exit_price"],leg["exit_reason"],
                 None if p["entry_tick"] == g.TARGETS.get(rec) else leg["quantity"])
                for leg in run["exit_legs"] if leg["position_id"] == p["position_id"]]

    pairs = []
    for a,b in zip(positions(old),positions(data),strict=True):
        tick = a["entry_tick"]
        target = tick == g.TARGETS.get(rec)
        if (any(a[k]!=b[k] for k in ("entry_tick","entry_rule","entry_price","entry_time",
                                      "initial_stop","points","slow_tp2","fast_tp2"))
                or exits(old,a) != exits(data,b)):
            raise ValueError(f"Entry or exit divergence {rec}/{tick}")
        if target:
            if (a["zone"]!="A" or b["zone"]!="B" or a["final_lots"]<=b["final_lots"]
                    or b["final_lots"]!=a["ordinary_lots"] or b["zone_reserve_used"]!=0):
                raise ValueError(f"Wrong ordinary size {rec}/{tick}")
        elif a["zone"]!=b["zone"] or a["final_lots"]!=b["final_lots"]:
            raise ValueError(f"Unexpected size change {rec}/{tick}")
        if tick == g.CONTROL.get(rec) and not (b["slow_tp2"] and b["final_lots"]==16):
            raise ValueError("December PE control changed")
        row = dict(record=rec,entry_tick=tick,entry_time=b["entry_time"],entry_rule=b["entry_rule"],
                   target=target,control=tick==g.CONTROL.get(rec),final_reason=b["final_reason"],
                   slow_tp2=b["slow_tp2"],fast_tp2=b["fast_tp2"],points=b["points"])
        for k in ("final_lots","daily_remaining","zone_reserve_used","sizing_loss","gross_pnl","fees","net_pnl"):
            row["before_"+k], row["after_"+k] = a[k],b[k]
            row["delta_"+k] = b[k]-a[k]
        pairs.append(row)
    g.f1.require_equal(fsum(p["delta_net_pnl"] for p in pairs),
                       data["sessions"][0]["net_pnl"]-float(session["net_pnl"]),rec)
    return pairs


def package(root, plan, metrics):
    manifest = g.review.read(root/"plan.json")
    if (manifest["runner_sha256"] != g.batch.file_hash(g.__file__)
            or g.batch.file_hash(g.REFERENCE) != g.ARCHIVE_SHA or g.old.code_hash()!=plan["code_sha256"]):
        raise ValueError("Changed study files")
    with ZipFile(g.REFERENCE) as z:
        sessions = {s["record"]:s for s in g.read_rows(z,"sessions")}
        parents = g.read_rows(z,"parent_positions")
    pairs, runs = [], []
    for rec in {**g.TARGETS,**g.CONTROL}:
        src, = [s for s in plan["sources"] if s["record"]==rec]
        data = g.review.read(root/(rec+".json"))
        g.verify(data,g.build_case(src["path"]),src,plan,root/"Workbooks",metrics)
        rows = compare(src,sessions[rec],data)
        pairs.extend(rows)
        s, = data["sessions"]
        runs.append(dict(record=rec,file=s["source_file"],ticks=s["ticks"],trades=len(rows),
                         decisions=len(data["decisions"]),net_before=float(sessions[rec]["net_pnl"]),
                         net_after=s["net_pnl"],daily_remaining_before=float(sessions[rec]["daily_remaining_end"]),
                         daily_remaining_after=s["daily_remaining_end"],elapsed_seconds=s["elapsed_seconds"]))
    actual = {(p["record"],p["entry_tick"]):p for p in pairs}
    if {k for k,p in actual.items() if p["target"]} != set(g.TARGETS.items()):
        raise ValueError("Missing target")
    # Reuse rests on every earlier allocation in that recording being unchanged.
    ledger = []
    for p in parents:
        rec, tick = p["record"], int(p["entry_tick"])
        m = metrics[rec,tick]
        after = actual.get((rec,tick))
        if (rec in g.TARGETS or rec in g.CONTROL) != (after is not None):
            raise ValueError(f"Missing replay evidence {rec}/{tick}")
        if m["withdrawn"] and not after:
            raise ValueError("Cannot reuse a recording with a changed allocation")
        lots = int(p["final_lots"])
        ledger.append(dict(record=rec,entry_time=p["entry_time"],**m,
                           evidence="replayed" if after else "unchanged F35-C",
                           slow_tp2=p["slow_tp2"]=="True",fast_tp2=p["fast_tp2"]=="True",
                           before_lots=lots,after_lots=after["after_final_lots"] if after else lots))
    summary = dict(reference=str(g.REFERENCE),report_sha256=g.batch.file_hash(__file__),
                   replays=len(runs),reused_recordings=len(sessions)-len(runs),trades_checked=len(pairs),
                   decisions_checked=sum(r["decisions"] for r in runs),resized=sum(p["target"] for p in pairs),
                   unchanged_entries_and_exit_paths=True)
    for outcome in ("slow_tp2","fast_tp2"):
        cohort = [p for p in ledger if p["promoted"] and p[outcome]]
        if len(cohort)!=(10 if outcome=="slow_tp2" else 12) or any(
                p["before_lots"]!=p["after_lots"] for p in cohort):
            raise ValueError(f"Changed enlarged {outcome} winner")
        summary[outcome] = dict(enlarged_preserved=len(cohort),enlarged_replayed=sum(
            p["evidence"]=="replayed" for p in cohort),all_replayed_winners=sum(p[outcome] for p in pairs))
    for k in ("final_lots","zone_reserve_used","sizing_loss","gross_pnl","fees","net_pnl"):
        summary["delta_"+k] = fsum(p["delta_"+k] for p in pairs)
    g.batch.save_json(root/"summary.json",summary)
    target = root/"GateF36C_analysis.zip"
    with ZipFile(target.with_suffix(".tmp"),"w",ZIP_DEFLATED) as z:
        for name, rows in (("comparison",pairs),("parent_evidence",ledger),("sessions",runs)):
            path = root/(name+".csv")
            with path.open("w",encoding="utf-8-sig",newline="") as stream:
                writer = csv.DictWriter(stream,fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            z.write(path,path.name)
        for path in sorted(root.glob("*.json")):
            z.write(path,path.name)
    target.with_suffix(".tmp").replace(target)
    print(summary,flush=True)
    print(target,flush=True)
