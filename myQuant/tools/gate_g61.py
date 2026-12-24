"""Reconcile the completed 21 December G6 run. Never replay or edit its evidence.

Run python -B -m myQuant.tools.gate_g61 to check. Add --report to create
a separate summary and a 14-row audit of the two legacy sessions.
"""
import argparse
from collections import Counter
import csv
from decimal import Decimal
import io
import json
from zipfile import ZipFile

from myQuant.core.transaction_costs import affordable_lots, decimal_rates
from myQuant.tools import gate_g6 as g6

RUN = g6.OUTPUT / "20261221_131441_151248"
G6_SHA = "b5d467565b0b8bdb13fc676a000e863b99a3c54cfccefff51cabc2d8897104e0"
OUTPUT = g6.OUTPUT.parent / "GateG61" / RUN.name
LEGACY = {"E108": "F34C", "D20": "F34B"}


def requested(row, session, reserve, rates):
    """Reconstruct the two preliminary affordability checks before zone admission."""
    ordinary = Decimal(str(session["starting_capital"]))
    cash = ordinary + Decimal(str(reserve))
    unit = row["lot_size"]
    price = Decimal(str(row["entry_price"]))
    stop = Decimal(str(row["initial_stop"]))
    risk = Decimal(str(session["risk_per_trade_percent"])) / 100
    # Premium affordability includes funded cash. The extra point of sizing
    # distance is then budgeted against ordinary capital only.
    ceiling = affordable_lots(int(cash // (price * unit)), unit, price, stop, rates,
                              cash=cash, risk_budget=cash * risk)
    adverse = max(Decimal(0), stop - Decimal(str(session["reserve_points"])))
    return affordable_lots(ceiling, unit, price, adverse, rates, risk_budget=ordinary * risk)


def reconcile_session(src, reference, actual, cfg):
    record = src["record"]
    session, = reference["session"]
    risk = cfg["risk"]
    zone = risk["zone_sizing"]
    reserve = zone["special_reserve"]
    rates = decimal_rates(risk)
    legacy = record in LEGACY
    if (session["starting_capital"] != cfg["capital"]["dummy_capital"]
            or session["special_reserve"] != (0 if legacy else reserve)
            or (legacy and src["origin"] != LEGACY[record])
            or session["reserve_points"] != zone["reserve_points"]
            or session["risk_per_trade_percent"] != risk["risk_per_trade_percent"]
            or session["daily_loss_limit_percent"] != risk["daily_loss_limit_percent"]
            or session["max_lots_enabled"] or session["max_lots_cap_on_loss_enabled"]
            or decimal_rates(session) != rates):
        raise ValueError(f"{record} unexpected sizing basis")

    # Keep every original G6 comparison, including requested_lots. Only the
    # two legacy sessions can have that difference and both values must fit.
    differences = list(g6.differences(record, reference, actual))
    for d in differences:
        if not (legacy and d["table"] == "positions" and d["field"] == "requested_lots"):
            raise ValueError(f"Unexplained G6 difference {d}")

    audit = []
    actual_by_tick = g6.indexed(actual["positions"])
    for key, old in g6.indexed(reference["positions"]).items():
        new = actual_by_tick[key]
        tick, occurrence = key
        before = requested(old, session, session["special_reserve"], rates)
        after = requested(new, session, reserve, rates)
        if (old["requested_lots"], new["requested_lots"]) != (before, after):
            raise ValueError(f"{record} tick {tick} preliminary sizing does not reconcile")
        if legacy:
            if old["zone_reserve_used"] != 0 or new["zone_reserve_used"] != 0:
                raise ValueError(f"{record} tick {tick} reserve was actually used")
            audit.append(dict(
                record=record, origin=src["origin"], entry_tick=tick, occurrence=occurrence,
                entry_time=old["entry_time"], entry_price=old["entry_price"], zone=old["zone"],
                ordinary_capital=session["starting_capital"], archived_reserve=session["special_reserve"],
                native_reserve=reserve, archived_request=old["requested_lots"], archived_calculated=before,
                native_request=new["requested_lots"], native_calculated=after,
                approved_lots=new["approved_lots"], archived_final_lots=old["final_lots"],
                native_final_lots=new["final_lots"], quantity=new["quantity"],
                reserve_used=new["zone_reserve_used"], net_pnl=new["net_pnl"],
                result="RECONCILED" if before != after else "MATCH"))
    return differences, audit


def verify():
    original = RUN / g6.ARCHIVE
    if g6.file_hash(original) != G6_SHA:
        raise ValueError("Original G6 archive changed")
    # Verify the F38-B archive, sources, native frozen config and historical
    # evidence with G6's original preflight. No trader is constructed.
    plan, refs = g6.inputs()
    with ZipFile(original) as z:
        if json.loads(z.read("plan.json")) != plan or g6.review.read(RUN / "plan.json") != plan:
            raise ValueError("G6 plan changed")
        summary = json.loads(z.read("summary.json"))
        raw = list(csv.DictReader(io.TextIOWrapper(z.open("Analysis/differences.csv"),
                                                   encoding="utf-8-sig")))
    cfg = g6.build_case(plan["sources"][0]["path"])
    token = g6.review.checksum(plan)
    actual, differences, audit = [], [], []
    for n, (src, ref) in enumerate(zip(plan["sources"], refs, strict=True), 1):
        saved = g6.restore(RUN, n, token)
        diff, detail = reconcile_session(src, ref, saved, cfg)
        actual.append(saved)
        differences.extend(diff)
        audit.extend(detail)

    # The pinned ZIP fixes the exact ticks, occurrences and both original values.
    if ([{k: str(v) for k, v in row.items()} for row in differences] != raw
            or Counter(d["record"] for d in differences) != {"E108": 8, "D20": 3}
            or Counter(r["record"] for r in audit) != {"E108": 8, "D20": 6}):
        raise ValueError("Differences or legacy coverage do not match the completed G6 run")
    totals = g6.totals(actual)
    if (summary != dict(status="DIFFERENCES", differences=len(raw),
                        archived=plan["expected"], native=totals)
            or totals != plan["expected"]):
        raise ValueError("Original or reconstructed G6 totals disagree")
    return dict(study="G6.1", status="RECONCILED", original_status=summary["status"],
                original_differences=len(raw), explained=len(differences), unexplained=0,
                preliminary_pairs_verified=totals["trades"], legacy_trades=len(audit),
                tp1_adjustments=sum(len(a["tp1_ratchet"]) for a in actual),
                f38c_sha256=plan["reference_sha256"], g6_sha256=G6_SHA,
                native_config_sha256=plan["native_config_sha256"], matched_totals=totals), audit


def write_report(folder, result, audit):
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "preliminary_sizing.csv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(audit[0]))
        writer.writeheader()
        writer.writerows(audit)
    with (folder / "summary.json").open("x", encoding="utf-8") as f:
        json.dump(result, f, indent=2, allow_nan=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="Create a separate G6.1 report once")
    args = parser.parse_args()
    result, audit = verify()
    if args.report:
        write_report(OUTPUT, result, audit)
        print(OUTPUT)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
