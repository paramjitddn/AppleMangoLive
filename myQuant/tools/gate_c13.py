"""Gate C1.3. Full Astra FILE_PAPER replays with 0, 0.5 and 1 extra sizing point.

Run python -B -m myQuant.tools.gate_c13 --check, then omit --check to run.
Use --resume-latest after an interruption. Each CE or PE file runs in isolation.
"""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from math import fsum, isclose
from pathlib import Path

from openpyxl import load_workbook

from myQuant.config.defaults import GATE_C13
from myQuant.core.transaction_costs import decimal_rates, round_trip_cost
from myQuant.live.paper_calibration import _session
from myQuant.tools import gate_b32 as batch
from myQuant.tools.gate_b33 import option_side, recording_side

ANALYSIS_ZIP = "GateC13_analysis.zip"
# SHA-256 of the sorted, concatenated 149 source hashes in the reviewed Astra set.
ASTRA_DIGEST = "05f16408261cdd3300ecc4af21aea38f61dc84e91f3b636fce673e96d59cba3c"


def build_case(path, percent, reserve):
    if (percent, reserve) not in GATE_C13["cases"]:
        raise ValueError("Unexpected Gate C1.3 case")
    study = dict(side=option_side(path), policy=f"R0_reserve_{round(reserve * 100):03d}",
                 reserve_points=reserve, fast_tp2_seconds=GATE_C13["fast_tp2_seconds"])
    return batch.build_case(path, percent, 0, settings=GATE_C13, sizing_study=study)


def _signature(rows):
    # Workbook times have whole-second resolution. IDs vary with each replay.
    legs = [(str(a), str(b), float(p), float(q), int(n), reason) for a, b, p, q, n, reason in rows]
    return sha256(json.dumps(legs).encode()).hexdigest()


def _reference(book):
    wb = load_workbook(book, read_only=True, data_only=True, keep_links=False)
    try:
        header, values = wb["Run Metadata"].values
        meta = dict(zip(header, values))
        rows = list(wb["Forward Test Results"].values)
        if (meta["run_profile"] != "FILE_PAPER" or meta["entry_diagnostics_complete"] is not True
                or meta["session_log_source"] != "complete_capture_v1"
                or len(rows) - 19 != meta["accepted_entries"] + meta["committed_tp1"]):
            raise ValueError(f"Invalid Astra workbook: {book}")
        return meta, _signature((*row[5:10], row[13]) for row in rows[19:])
    finally:
        wb.close()


def plan(archive, input_dir, *, quiet=False):
    # The older B3 archive lacks the December extension. Join directly to
    # Astra by name AND file hash. Never replace a missing recording.
    refs = {}
    for book in sorted(archive.glob("ft-*.xlsx")):
        meta, legs = _reference(book)
        name = meta["source_file"]
        if name in refs:
            raise ValueError(f"Duplicate Astra recording: {name}")
        refs[name] = (meta, legs)
    hashes = sorted(m["source_sha256"] for m, _ in refs.values())
    if len(set(hashes)) != 149 or sha256("".join(hashes).encode()).hexdigest() != ASTRA_DIGEST:
        raise ValueError("Expected the 149 reviewed Astra workbooks in " + str(archive))

    # An explicit input folder is only for smoke tests with a verified subset.
    paths = sorted(input_dir.resolve().glob("*.csv") if input_dir else
                   (p for p in GATE_C13["recordings"].rglob("*.csv") if p.name in refs))
    if not paths or (input_dir is None and {p.name for p in paths} != set(refs)):
        missing = sorted(set(refs) - {p.name for p in paths})
        raise ValueError(f"Missing Astra recordings: {missing[:5]}")
    if len({p.name for p in paths}) != len(paths):
        raise ValueError("Ambiguous Astra filenames under the recordings folder")
    reference = _session(build_case(paths[0], 10, 0.0))
    for key in ("case_id", "source_file", "source_sha256", "side", "policy",
                "reserve_points", "sizing_distance_points", "fast_tp2_seconds"):
        reference.pop(key)
    items = []
    for path in paths:
        if path.name not in refs:
            raise ValueError(f"Recording outside Astra: {path}")
        meta, _ = refs[path.name]
        for key, value in reference.items():
            if meta.get(key) != value:
                raise ValueError(f"{key} differs from Astra for {path.name}")
        items.append((path, {key: meta[key + "_rules_sha256"] for key in ("entry", "avoid")}))
    result = batch.plan(archive, input_dir, matrix=GATE_C13["cases"], make_case=build_case, items=items)
    for source in result["sources"]:
        path = Path(source["path"])
        meta, signature = refs[path.name]
        if source["sha256"] != meta["source_sha256"]:
            raise ValueError(f"Recording differs from Astra: {path}")
        source.update(side=recording_side(path), astra_legs=signature)
    counts = Counter(s["side"] for s in result["sources"])
    if input_dir is None and counts != {"CE": 78, "PE": 71}:
        raise ValueError(f"Unexpected Astra side counts: {counts}")
    result.update(study="C1.3", subset=input_dir is not None, sides=dict(counts))
    if not quiet:
        print(f"{'Subset' if input_dir else 'Full Astra'} | CE {counts['CE']}, PE {counts['PE']} | "
              "12-point stop, R0, sizing at 12 / 12.5 / 13 points")
    return result


def _signature_from_sales(sales):
    def stamp(t):
        return datetime.fromisoformat(t).strftime("%Y-%m-%d %H:%M:%S")
    return _signature((stamp(t["entry_time"]), stamp(t["exit_time"]), t["entry_price"],
                       t["exit_price"], t["quantity"], t["exit_reason"]) for t in sales)


def replay(cfg, source, rules, folder, reserve, *, before_session=None, after_session=None):
    data = batch.replay(cfg, source, rules, folder, 0, before_session=before_session, after_session=after_session)
    session, = data["sessions"]
    study = cfg["gate_c13"]
    if (source["side"] != study["side"] or reserve != study["reserve_points"]
            or any(session.get(k) != v for k, v in study.items())):
        raise ValueError("Workbook differs from the frozen sizing case")
    if reserve == 0 and _signature_from_sales(data["exit_legs"]) != source["astra_legs"]:
        raise ValueError(f"Reference fills differ from Astra: {source['path']}")
    rates = decimal_rates(cfg["risk"])
    for e in data["entry_sizing"]:
        if (e["reserve_points"] != reserve or not isclose(e["entry_price"] - e["initial_stop"], 12)
                or not isclose(e["sizing_exit"], max(0, e["initial_stop"] - reserve))
                or e["sizing_loss"] > min(e["daily_remaining"], e["per_trade_budget"]) + 1e-6):
            raise ValueError(f"Unexpected stop or sizing budget for {e['position_id']}")
        # Compare every case at the same adverse price and its own realized balance.
        price = Decimal(str(e["entry_price"]))
        qty = e["quantity"]
        adverse = max(Decimal(0), price - 13)
        loss = float((price - adverse) * qty + round_trip_cost(qty, price, adverse, rates))
        e.update(loss_at_13=loss, over_daily_at_13=loss > e["daily_remaining"] + 1e-6,
                 over_trade_at_13=loss > e["per_trade_budget"] + 1e-6)
        if reserve == 1 and not isclose(loss, e["sizing_loss"], abs_tol=1e-6):
            raise ValueError("Inconsistent 13-point risk evidence")
    return data


def _totals(rows):
    def total(field):
        return fsum(r[field] for r in rows)

    return dict(positions=len(rows), lots=sum(r["final_lots"] for r in rows),
                tp1=sum(r["tp1"] for r in rows), tp2=sum(r["tp2"] for r in rows),
                slow_tp2=sum(r["slow_tp2"] for r in rows),
                gross_win_points=fsum(max(0, r["gross_points"]) for r in rows),
                gross_loss_points=fsum(min(0, r["gross_points"]) for r in rows),
                gross_points=total("gross_points"), fee_points=total("fee_points"),
                net_points=total("net_points"), net_pnl=total("net_pnl"),
                losses=sum(r["net_pnl"] < 0 for r in rows),
                loss_inr=fsum(min(0, r["net_pnl"]) for r in rows),
                above_daily_13=sum(r["over_daily_at_13"] for r in rows),
                above_trade_13=sum(r["over_trade_at_13"] for r in rows),
                above_either_13=sum(r["over_daily_at_13"] or r["over_trade_at_13"] for r in rows))


def summaries(tables):
    """One observation per position, weighted by the actual lot-rounded sales."""
    legs = defaultdict(list)
    for t in tables["exit_legs"]:
        legs[t["recording"], t["position_id"]].append(t)
    sessions = {s["recording"]: s for s in tables["sessions"]}
    by_file = defaultdict(list)
    rows = []
    for e in tables["entry_sizing"]:
        n = e["recording"]
        sales = legs.pop((n, e["position_id"]))
        final = sales[-1]
        tp1 = sales[0]["exit_reason"] == "Take Profit 1"
        tp2 = final["exit_reason"] == "Take Profit 2"
        seconds = ((datetime.fromisoformat(final["exit_time"]) -
                    datetime.fromisoformat(sales[0]["exit_time"])).total_seconds() if tp1 else None)
        if tp2 and seconds is None:
            raise ValueError("Missing TP1 before TP2")
        qty = e["quantity"]
        pnl = fsum(t["net_pnl"] for t in sales)
        row = dict(**e, final_time=final["exit_time"], final_reason=final["exit_reason"],
                   tp1=tp1, tp2=tp2, seconds_after_tp1=seconds,
                   slow_tp2=tp2 and seconds > sessions[n]["fast_tp2_seconds"],
                   gross_points=fsum(t["gross_pnl"] for t in sales)/qty,
                   fee_points=fsum(t["fees"] for t in sales)/qty, net_points=pnl/qty, net_pnl=pnl)
        by_file[n].append(row)
        rows.append(row)
    if legs:
        raise ValueError("Unexpected unmatched sales in session evidence")
    for n, s in sessions.items():
        totals = _totals(by_file[n])
        if (totals["positions"] != s["accepted_entries"] or totals["tp2"] != s["tp2"]
                or not isclose(totals["net_pnl"], s["net_pnl"], abs_tol=1e-6)):
            raise ValueError(f"Position reconciliation failed for {s['source_file']}")
        s.update(totals)
    groups = []
    for side in sorted({s["side"] for s in sessions.values()}):
        bot = [s for s in sessions.values() if s["side"] == side]
        for label, first in (("all", None), ("first", True), ("later", False)):
            selected = [r for r in rows if r["side"] == side and (first is None or r["first_trade"] == first)]
            groups.append(dict(side=side, policy=bot[0]["policy"], group=label, recordings=len(bot),
                               **_totals(selected)))
    return dict(position_points=rows, bot_summary=groups)


def comparisons(cases):
    # Compare each alternative against R0 on the same recording and engine tick.
    # Exit legs and random position IDs cannot identify corresponding entries.
    def index(case, side):
        rows = [r for r in case["position_points"] if r["side"] == side]
        result = {(r["recording"], r["entry_tick"]): r for r in rows}
        if len(result) != len(rows) or any(k[1] <= 0 for k in result):
            raise ValueError("Missing or ambiguous entry tick")
        return result

    totals = [r for case in cases for r in case["bot_summary"]]
    changes = []
    for ref in cases[0]["bot_summary"]:
        if ref["group"] != "all":
            continue
        side = ref["side"]
        original = index(cases[0], side)
        for case in cases[1:]:
            bot = next(r for r in case["bot_summary"] if r["side"] == side and r["group"] == "all")
            current = index(case, side)
            common = original.keys() & current.keys()
            retained = sum(original[k]["slow_tp2"] and current[k]["slow_tp2"] for k in common)
            changes.append(dict(
                side=side, policy=bot["policy"], reference=ref["policy"],
                matched=len(common), added=len(current)-len(common), missing=len(original)-len(common),
                resized=sum(original[k]["quantity"] != current[k]["quantity"] for k in common),
                slow_tp2_reference=ref["slow_tp2"], slow_tp2_retained=retained,
                slow_tp2_lost=ref["slow_tp2"]-retained, slow_tp2_gained=bot["slow_tp2"]-retained,
                **{"delta_"+key: bot[key]-ref[key] for key in _totals([])}))
    return dict(summary=totals, comparison=changes)


def package(root, manifest):
    batch.summarize(root, manifest, archive_name=ANALYSIS_ZIP,
                    summary_rows=summaries, comparison_rows=comparisons)


def main():
    batch.run_batch(GATE_C13, "Gate C1.3", __doc__, ANALYSIS_ZIP, plan, build_case, replay, package)


if __name__ == "__main__":
    main()
