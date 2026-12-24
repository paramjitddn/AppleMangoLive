"""Gate F2.2 | sequential, offline FILE_PAPER research. Run --check for the replay plan."""
import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import gc
from hashlib import sha256
from math import fsum
from pathlib import Path
import signal
from time import monotonic

from myQuant.core.transaction_costs import decimal_rates, order_costs, round_trip_cost
from myQuant.tools import gate_f1 as f1, gate_f22_rules as rules, gate_f22_report as report
from myQuant.tools.gate_f1 import batch, e1, require_equal, review
from myQuant.tools.gate_f22_rules import A, B, BASE, build_case

REFERENCE = f1.OUTPUT / "20261218_115231_249147"
OUTPUT = f1.OUTPUT.parent / "GateF22"
ARCHIVE = "GateF22_analysis.zip"
PLAN_HASH = "31a8cbb225f474e62452dae1da0a6cc8fd3e8d00ffb9f5e54d93f69508efe87e"
# Ordered SHA256 of the 176 F1_Z0 session file digests.
RECORDS = "c273482a2931a673539ac73142a04269885e24456f5a9441f4151d6d92e5cc41"


def manifest():
    """Verify the F1 engine without requiring an older E1 workbook tree."""
    path = REFERENCE / "plan.json"
    if batch.file_hash(path) != PLAN_HASH:
        raise ValueError("Unrecognized Gate F1 plan")
    old = review.read(path)
    current = e1.plan()
    digest = sha256(current["code_sha256"].encode())
    for module in (f1, f1.report, f1.e23):
        digest.update(Path(module.__file__).read_bytes())
    sources = old["sources"]
    if (old["code_sha256"] != digest.hexdigest() or len(sources) != 176
            or any(current[k] != old[k] for k in ("rules", "exit_csv_sha256"))
            or any(any(s[k] != v for k, v in new.items())
                   for s, new in zip(sources, current["sources"], strict=True))):
        raise ValueError("Engine, rules or sources differ from F1")
    for filename in (__file__, rules.__file__, report.__file__):
        digest.update(Path(filename).read_bytes())
    cases = {case: batch.calculate_config_hash(build_case(sources[0]["path"], case))
             for case in (BASE, A, B)}
    if cases[BASE] != old["config_hashes"][BASE]:
        raise ValueError("Changed F1 configuration")
    return dict(study="F2.2", cases=cases, reference=str(REFERENCE), reference_plan=PLAN_HASH,
                reference_records=RECORDS, code_sha256=digest.hexdigest(), rules=old["rules"],
                exit_csv_sha256=old["exit_csv_sha256"], sources=sources,
                parameters=f1.config_to_json_dict(build_case(sources[0]["path"], B))["gate_f22"])


def baseline(plan):
    digest = sha256()
    records = {}
    for n, src in enumerate(plan["sources"], 1):
        path = review.checkpoint(REFERENCE, BASE, n)
        digest.update(batch.file_hash(path).encode())
        data = review.read(path)
        f1.verify(data, build_case(src["path"], BASE), src, plan["rules"], path.parents[1]/"Workbooks", BASE)
        data["apple_decisions"] = rules.screen(data, src, plan["parameters"])
        records[n] = data
        if n % 40 == 0:
            print(f"Verified F1 {n}/{len(plan['sources'])}", flush=True)
    if digest.hexdigest() != RECORDS or sum(len(r["entry_sizing"]) for r in records.values()) != 977:
        raise ValueError("F1 checkpoints changed")
    counts = Counter(r["cohort"] for d in records.values() for r in d["apple_decisions"])
    if (counts["absent"], counts["intermittent"], counts["persistent"], counts["higher_efficiency"]) != (
            10, 6, 19, 35):
        raise ValueError(f"F2.1 cohort reproduction failed: {counts}")
    print(f"F1 verified | 176 recordings, 977 entries | APPLE cohorts {dict(counts)}", flush=True)
    return records


def trigger(data, case):
    # F2A can only diverge from F1 at a veto. F2B can only diverge from
    # the actual F2A trajectory at a persistent candidate, including retries.
    group = {A: "absent", B: "persistent"}[case]
    return next((r for r in data["apple_decisions"] if r["cohort"] == group), None)


def replay(cfg, src, hashes, books):
    data = batch.replay(cfg, src, hashes, books, 0, before_session=rules.install, after_session=rules.collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = e1.read_decisions(books / s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Sizing and funnel ticks differ")
    s.update(side=src["side"], study_id=src["study_id"], policy=cfg["gate_f22"]["case"],
             file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    return data


def audit(data, cfg, first):
    """Check the actual permission, both sizing ceilings and all settled legs."""
    s, = data["sessions"]
    rows, entries, legs = data["apple_decisions"], data["entry_sizing"], data["exit_legs"]
    case = cfg["gate_f22"]["case"]
    risk = cfg["risk"]
    actual = trigger(data, case)
    if not actual or actual["engine_tick"] != first["engine_tick"] or actual["hits"] != first["hits"]:
        raise ValueError("First F2.2 intervention differed from the screening evidence")
    for key in ("efficiency", "progress"):
        require_equal(actual[key], first[key], key)
    batch.verify_trades(entries, data["tp1_ratchet"], legs, 0)
    decisions = {d["entry_decision_id"]: d for d in data["decisions"]}
    observations = {r["entry_decision_id"]: r for r in rows}
    if len(observations) != len(rows) or len(decisions) != len(data["decisions"]):
        raise ValueError("Repeated decision ID")
    if [(d["entry_decision_id"], d["engine_tick"]) for d in data["decisions"] if d["executed"] and d["allowed"]] != [
            (e["entry_decision_id"], e["entry_tick"]) for e in entries]:
        raise ValueError("Decision/fill mismatch")
    for key, r in observations.items():
        d = decisions[key]
        veto = r["cohort"] == "absent"
        if (d["entry_rule"] != e1.APPLE or d["engine_tick"] != r["engine_tick"]
                or veto != (d["reason"] == rules.REASON)
                or veto and (d["allowed"] or d["executed"])):
            raise ValueError("APPLE decision did not match the study policy")
    if sum(d["reason"] == rules.REASON for d in decisions.values()) != sum(
            r["cohort"] == "absent" for r in rows):
        raise ValueError("Missing veto evidence")
    realized = 0.
    for i, e in enumerate(entries):
        ev = observations.get(e["entry_decision_id"])
        if bool(ev) != (i > 0 and e["entry_rule"] == e1.APPLE):
            raise ValueError("Missing or unexpected APPLE observation")
        raised = ev and rules.action(case, ev["cohort"]) == "resize"
        zone, normal, cap = e["zone"], e["ordinary_lots"], e["zone_lots"]
        lots, qty, price = e["final_lots"], e["quantity"], e["entry_price"]
        if (zone not in ("FIRST", "A", "B", "C") or (zone == "FIRST") != (not i)
                or e["first_trade"] != (not i) or (not i and lots > 2) or lots <= 0
                or qty != lots * e["lot_size"] or lots > min(e["approved_lots"], cap)
                or (raised and zone != "C") or (zone != "C" and cap != normal)
                or (zone == "C" and cap > (normal*3//4 if raised else normal//2))):
            raise ValueError("Invalid zone sizing or first trade")
        daily = 15000 + realized
        require_equal(e["daily_remaining"], daily, "daily allowance")
        require_equal(e["per_trade_budget"], 30000, "per-trade limit")
        require_equal(e["initial_stop"], price-12, "stop")
        require_equal(e["zone_reserve_used"], 0, "reserve")
        limit = min(daily, 15000 if zone == "C" else 30000)
        require_equal(e["zone_risk_budget"], limit, "zone budget")
        adverse = max(Decimal(0), Decimal(str(price))-13)
        fees = float(round_trip_cost(qty, Decimal(str(price)), adverse, decimal_rates(risk)))
        loss = (price-float(adverse))*qty + fees
        require_equal(e["sizing_loss"], loss, "buffered loss")
        if loss > limit+1e-5 or price*qty+fees > 300000.00001:
            raise ValueError("Risk or cash exceeded")
        sales = [a for a in legs if a["position_id"] == e["position_id"]]
        fee = order_costs(price*qty, risk, is_buy=True)["total_costs"]
        for sale in sales:
            if sale["quantity"] <= 0 or sale["quantity"] % e["lot_size"]:
                raise ValueError("Invalid sale quantity")
            fee += order_costs(sale["exit_price"]*sale["quantity"], risk, is_buy=False)["total_costs"]
            require_equal(sale["gross_pnl"], (sale["exit_price"]-price)*sale["quantity"], "gross")
            require_equal(sale["net_pnl"], sale["gross_pnl"]-sale["fees"], "net")
            realized += sale["net_pnl"]
        require_equal(fsum(a["fees"] for a in sales), fee, "costs")
    for key in ("net_pnl", "gross_pnl", "fees"):
        require_equal(s[key], fsum(a[key] for a in legs), key)
    require_equal(s["daily_remaining_end"], 15000+realized, "closing allowance")


def verify(data, cfg, src, hashes, books, first):
    s, = data["sessions"]
    book = books / s["workbook"]
    unsigned = dict(data, sessions=[{k: v for k, v in s.items() if k != "evidence_sha256"}])
    if (s["evidence_sha256"] != review.checksum(unsigned) or book.parent != books
            or batch.file_hash(book) != s["workbook_sha256"] or s["policy"] != cfg["gate_f22"]["case"]
            or s["config_hash"] != batch.calculate_config_hash(cfg)
            or any(s[k+"_rules_sha256"] != v for k,v in hashes.items())
            or (s["source_sha256"], s["ticks"], s["last_tick"], s["study_id"], s["side"]) !=
               (src["sha256"], src["ticks"], src["last_tick"], src["study_id"], src["side"])
            or s["run_profile"] != "FILE_PAPER" or not s["entry_diagnostics_complete"]
            or s["session_log_source"] != "complete_capture_v1" or s["accepted_entries"] != len(data["entry_sizing"])
            or (s["daily_limit"], s["starting_capital"], s["first_trade_lots"], s["special_reserve"],
                s["sizing_distance_points"], s["zone_c_fraction"]) != (15000, 300000, 2, 0, 13, .5)):
        raise ValueError(f"Changed or incomplete evidence for {book}")
    audit(data, cfg, first)

def run(root, plan, baselines, *, check=False, stopping=lambda: False):
    results = {k: {} for k in (BASE, A, B)}
    todo = saved = unknown = fresh = 0
    started = monotonic()
    for n, src in enumerate(plan["sources"], 1):
        if stopping():
            return False
        data, origin = baselines[n], BASE
        results[BASE][n] = (origin, data)
        for case in (A, B):
            if stopping():
                return False
            first = trigger(data, case)
            record = review.checkpoint(root, case, n) if root else None
            if not first:
                if record and record.exists():
                    raise ValueError(f"Unexpected replay checkpoint {record}")
                results[case][n] = (origin, data)
                continue
            cfg = build_case(src["path"], case)
            books = record.parents[1]/"Workbooks" if record else None
            if record and record.is_file():
                data = review.read(record)
                verify(data, cfg, src, plan["rules"], books, first)
                saved += 1
            elif check:
                todo += 1
                if case == A:
                    unknown += 1
                break
            else:
                if (batch.file_hash(src["path"]) != src["sha256"]
                        or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
                    raise ValueError("Input changed during replay")
                print(f"Recording {n:03}/{len(baselines)} | {case} | {Path(src['path']).name} | "
                      f"first intervention tick {first['engine_tick']}", flush=True)
                books.mkdir(parents=True, exist_ok=True)
                data = replay(cfg, src, plan["rules"], books)
                verify(data, cfg, src, plan["rules"], books, first)
                record.parent.mkdir(exist_ok=True)
                batch.save_json(record, data)
                fresh += 1
                print(f"Saved {case} {n:03} | {saved+fresh} verified replays | "
                      f"{data['sessions'][0]['elapsed_seconds']:.1f}s | "
                      f"{(monotonic()-started)/60:.1f} min this run", flush=True)
                gc.collect()
            origin = case
            results[case][n] = (origin, data)
    if check:
        print(f"{saved} completed replays verified. {todo} remaining, plus up to {unknown} "
              "if F2A replacement decisions require F2B. No files written or replays started.")
        return True
    if stopping():
        return False
    if review.read(root/"plan.json") != plan or manifest() != plan:
        raise ValueError("Inputs or settings changed before packaging")
    print(f"Packaging {len(baselines)*3} results from {saved+fresh} replays and verified reuse.", flush=True)
    report.package(root, results, ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate without creating a run")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume-latest", action="store_true")
    group.add_argument("--resume", type=Path)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print(f"No unfinished Gate F2.2 run in {output}. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root/ARCHIVE).is_file() and not args.check:
            print("Gate F2.2 already complete.")
            return
    print("Gate F2.2 | sequential FILE_PAPER | checking original F1_Z0 and recording hashes...", flush=True)
    plan = manifest()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Code, records, settings or rules changed. Refusing to mix results.")
    records = baseline(plan)
    jobs = Counter(A if trigger(d, A) else B for d in records.values() if trigger(d, A) or trigger(d, B))
    seconds = sum(d["sessions"][0]["elapsed_seconds"] for d in records.values() if trigger(d, A) or trigger(d, B))
    print(f"Initial plan | {jobs[A]} F2A and {jobs[B]} direct F2B | "
          f"{len(records)-sum(jobs.values())} recordings unchanged in both | "
          f"about {seconds/60:.0f} min at F1 speed, plus any F2B replays after F2A", flush=True)
    if root is None and not args.check:
        root = output / datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root/"plan.json", plan)
    if args.check:
        run(root, plan, records, check=True)
        return
    print(f"Run folder: {root}\nCtrl+C once to pause after the active recording.", flush=True)
    f1.setup_logging()
    stop = False

    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Finishing active replay and saving checkpoint.", flush=True)

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, plan, records, stopping=lambda: stop):
            print("Paused. Use --resume-latest to continue.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
