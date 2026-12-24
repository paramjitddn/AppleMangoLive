"""Gate B3.5A. Run four independent PE FILE_PAPER sessions per recording.

From AppleMango use python -B -m myQuant.tools.gate_b35a --check, no flags
to start, or --resume-latest after the interrupted process has stopped.
"""
from collections import defaultdict
from math import fsum
from types import SimpleNamespace

from myQuant.config.defaults import GATE_B35A
from myQuant.live.position_points import calculate_position_points
from myQuant.tools import gate_b32 as batch, gate_b33 as tp1

ANALYSIS_ZIP = "GateB35A_analysis.zip"


def build_case(path, percent, policy):
    if tp1.option_side(path) != "PE" or (percent, policy) not in GATE_B35A["cases"]:
        raise ValueError("Gate B3.5A requires a PE recording and a configured case")
    study = dict(GATE_B35A["thresholds"], study_id="B3.5A", side="PE", policy=policy)
    distance = GATE_B35A["allowances"][policy]
    return batch.build_case(path, percent, distance, study=study, settings=GATE_B35A)


def plan(archive, input_dir):
    manifest = batch.plan(archive, input_dir, matrix=GATE_B35A["cases"], make_case=build_case,
                          include=lambda path: tp1.option_side(path) == "PE")
    for src in manifest["sources"]:
        src["side"] = tp1.recording_side(src["path"])
    manifest.update(study="B3.5A", thresholds=GATE_B35A["thresholds"],
                    allowances=GATE_B35A["allowances"])
    print(f"PE only. Maximum points below entry after TP1: {manifest['allowances']}")
    return manifest


POINT_FIELDS = ("fixed_split_points", "gross_points", "net_points")


def _totals(positions):
    """One observation per closed position, independent of the size of other trades."""
    count = len(positions)
    result = {}
    for field in POINT_FIELDS:
        total = fsum(p[field] for p in positions)
        result[field] = total
        result["mean_" + field] = total / count if count else None
        result["negative_" + field] = fsum(min(0, p[field]) for p in positions)
    result["fee_points"] = result["gross_points"] - result["net_points"]
    return result


def _positions(tables):
    legs = defaultdict(list)
    for leg in tables["exit_legs"]:
        legs[leg["recording"], leg["position_id"]].append(leg)

    result = []
    for entry in tables["entry_sizing"]:
        key = entry["recording"], entry["position_id"]
        sales = legs.pop(key, [])
        if not sales or sum(s["quantity"] for s in sales) != entry["quantity"]:
            raise ValueError(f"Unreconciled closed position {key}")
        # Reuse the workbook calculation, including the actual lot-rounded split.
        gross, net = calculate_position_points(SimpleNamespace(**s) for s in sales)
        if gross is None:
            raise ValueError(f"Invalid points evidence for {key}")
        last = sales[-1]
        final_move = last["exit_price"] - entry["entry_price"]
        # Compare the two recorded price moves at a constant 50/50 weight.
        # A single exit (including a fully closed TP1) has just one move.
        split = len(sales) == 2 and sales[0]["exit_reason"] == "Take Profit 1"
        if len(sales) > 1 and not split:
            raise ValueError(f"Unexpected PE exit sequence for {key}")
        fixed = ((sales[0]["exit_price"] - entry["entry_price"] + final_move) / 2
                 if split else final_move)
        result.append(dict(
            recording=entry["recording"], source_file=entry["source_file"], policy=entry["policy"],
            position_id=entry["position_id"], first_trade=entry["first_trade"],
            entry_tick=entry["entry_tick"], entry_time=entry["entry_time"],
            entry_price=entry["entry_price"], quantity=entry["quantity"],
            final_reason=last["exit_reason"], final_exit_points=final_move,
            fixed_split_points=fixed, gross_points=gross, fee_points=gross-net, net_points=net,
            net_pnl=fsum(s["net_pnl"] for s in sales)))
    if legs:
        raise ValueError("Unmatched exits in PE points report")
    return result


def summaries(tables):
    result = tp1.summaries(tables)
    positions = result["position_points"] = _positions(tables)
    by_recording = defaultdict(list)
    for row in positions:
        by_recording[row["recording"]].append(row)
    for session in tables["sessions"]:
        session.update(_totals(by_recording[session["recording"]]))
    result["bot_summary"][0].update(_totals(positions))

    groups = []
    for first in (True, False):
        entries = [r for r in positions if r["first_trade"] == first]
        sales = [r for r in tables["tp1_outcomes"] if r["first_trade"] == first]
        profits = [r["net_pnl"] for r in entries]
        groups.append(dict(
            side="PE", policy=tables["sessions"][0]["policy"], first_trade=first,
            positions=len(entries), tp1=len(sales),
            dip_qualified=sum(r["qualifies_r1"] for r in sales),
            allowance_used=sum((r["actual_allowance_points"] or 0) > 0 for r in sales),
            tp2=sum(r["final_reason"] == "Take Profit 2" for r in sales),
            slow_tp2=sum(r["outcome"] == "slow_tp2" for r in sales),
            losses=sum(p < 0 for p in profits), negative_total=sum(p for p in profits if p < 0),
            net=sum(profits), **_totals(entries)))
    result["first_trade_summary"] = groups
    return result


def comparisons(cases):
    """Include all trades in policy deltas. Match entries separately to isolate exit changes."""
    totals = {}
    entries = {}
    for case in cases:
        bot, = case["bot_summary"]
        policy = bot["policy"]
        totals[policy, "all"] = bot
        for row in case["first_trade_summary"]:
            totals[policy, "first" if row["first_trade"] else "later"] = row
        # Every case uses the same recording list. Position IDs vary by replay.
        rows = case["position_points"]
        entries[policy] = {(r["recording"], r["entry_tick"], r["entry_price"]): r for r in rows}
        if len(entries[policy]) != len(rows):
            raise ValueError(f"Ambiguous PE entry in {policy}")

    summary = []
    for (policy, group), row in totals.items():
        item = dict(policy=policy, group=group, positions=row["positions"], net_inr=row["net"])
        item.update({k: v for k, v in row.items() if k.endswith("_points")})
        for ref in ("R0", "conditional"):
            for field in POINT_FIELDS:
                item[f"delta_{field}_vs_{ref}"] = row[field] - totals[ref, group][field]
        summary.append(item)

    changes = []
    for policy, current in entries.items():
        for ref in ("R0", "conditional"):
            if policy == ref or policy == "R0":
                continue
            baseline = entries[ref]
            for key in sorted(current.keys() | baseline.keys()):
                new, old = current.get(key), baseline.get(key)
                row = new or old
                item = dict(policy=policy, reference=ref, recording=key[0], source_file=row["source_file"],
                            entry_tick=key[1], entry_price=key[2], entry_time=row["entry_time"],
                            match="both" if new and old else "added" if new else "removed",
                            first_trade=new and new["first_trade"], reference_first_trade=old and old["first_trade"])
                # Added/removed entries contribute their full signed result to the
                # session difference. Only paired entries have a comparable final price.
                for field in POINT_FIELDS:
                    item["delta_" + field] = (new[field] if new else 0) - (old[field] if old else 0)
                item["delta_final_exit_points"] = (
                    new["final_exit_points"] - old["final_exit_points"] if new and old else None)
                changes.append(item)
    return {"points_comparison": summary, "points_change_by_entry": changes}


def package(root, manifest):
    batch.summarize(root, manifest, archive_name=ANALYSIS_ZIP,
                    extra_tables=("tp1_outcomes", "tp1_paths"), summary_rows=summaries,
                    comparison_rows=comparisons)


def main():
    batch.run_batch(GATE_B35A, "Gate B3.5A", __doc__, ANALYSIS_ZIP,
                    plan, build_case, tp1.replay, package)


if __name__ == "__main__":
    main()
