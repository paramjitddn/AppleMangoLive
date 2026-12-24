"""Gate F1. Compare two ordinary FILE_PAPER reserve settings with protected E1.

python -B -m myQuant.tools.gate_f1 --check
Omit --check to start. Ctrl+C once pauses after the in-flight sessions.
Use --resume-latest to continue. Start and resume are sequential by default.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import gc
import logging
from math import fsum, isclose
from pathlib import Path
import signal
from time import monotonic

from myQuant.core.transaction_costs import order_costs, decimal_rates, round_trip_cost
from myQuant.tools import gate_e1 as e1, gate_e23 as e23, gate_f1_report as report
from myQuant.tools.gate_e1 import batch, review, rules_path
from myQuant.utils.config_helper import config_to_json_dict, validate_and_freeze_config

OUTPUT = e1.OUTPUT.parent / "GateF1"
ARCHIVE = "GateF1_analysis.zip"
BASE = e23.BASE
REFERENCE, ZERO, FUNDED = report.POLICIES
CASES = {ZERO: 0.0, FUNDED: 100_000.0}
# SHA256 over ordered E1_PROTECTION 001..176 checkpoint SHA256 hex strings.
E1_RECORDS = "81a7dd987b2c1c619e644b5643361050727055f0dfa54630da91eab696ec23e0"


def build_case(path, case):
    """Same defaults and APPLE switch as E1. Never submit a historical study label."""
    cfg = config_to_json_dict(e1.build_case(path, e23.PROTECTED))
    del cfg["gate_b32_case"]
    z = cfg["risk"]["zone_sizing"]
    z.update(enabled=True, special_reserve=CASES[case])
    frozen = validate_and_freeze_config(cfg)
    if (frozen["run_profile"], frozen["data_source"]["kind"], frozen["capital"]["kind"],
        frozen["execution"]["kind"], frozen["file_apple_protection"], z["zone_c_fraction"],
        z["reserve_points"]) != ("FILE_PAPER", "FILE", "DUMMY", "PAPER", True, .5, 1):
        raise ValueError("F1 requires protected file paper, half C and a one-point buffer")
    return frozen


def historical_config(path):
    # The archived config predates zone sizing. Require every other field to match.
    old = config_to_json_dict(e1.build_case(path, e23.PROTECTED))
    del old["risk"]["zone_sizing"]
    return old


def require_equal(actual, expected, label):
    if not isclose(actual, expected, abs_tol=1e-5, rel_tol=1e-10):
        raise ValueError(f"{label} differs: {actual} vs {expected}")


def audit(data, cfg, src, *, reference=False):
    """Independently reconcile filled lots, chronological risk, settled legs and charges."""
    s, = data["sessions"]
    entries, legs = data["entry_sizing"], data["exit_legs"]
    batch.verify_trades(entries, data["tp1_ratchet"], legs, 0)
    if (s["source_file"] != Path(src["path"]).name or s["side"] != src["side"]
            or s["study_id"] != src["study_id"] or s["accepted_entries"] != len(entries)
            or s["session_log_source"] != "complete_capture_v1" or not s["entry_diagnostics_complete"]
            or not s["file_apple_protection"] or s["run_profile"] != "FILE_PAPER"
            or (s["daily_limit"], s["starting_capital"], s["first_trade_lots"],
                s["risk_per_trade_percent"], s["daily_loss_limit_percent"]) != (15000, 300000, 2, 10, 5)):
        raise ValueError(f"Wrong risk settings or incomplete evidence for {src['path']}")
    risk = cfg["risk"]
    if not reference:
        reserve = risk["zone_sizing"]["special_reserve"]
        if (s["zone_sizing"], s["zone_c_fraction"], s["special_reserve"],
                s["sizing_distance_points"]) != (True, .5, reserve, 13):
            raise ValueError("Wrong sizing settings in the workbook")
    fills = [(d["entry_decision_id"], d["engine_tick"], d["entry_rule"])
             for d in data["decisions"] if d["executed"] and d["allowed"]]
    if fills != [(e["entry_decision_id"], e["entry_tick"], e["entry_rule"]) for e in entries]:
        raise ValueError("Permission and fill mismatch")
    realized, previous = 0., None
    for i, e in enumerate(entries):
        qty, lots, price = e["quantity"], e["final_lots"], e["entry_price"]
        sales = [a for a in legs if a["position_id"] == e["position_id"]]
        if (qty <= 0 or qty != lots * e["lot_size"] or e["first_trade"] != (i == 0)
                or (not i and lots > 2) or lots > e["approved_lots"]
                or (previous and e["entry_time"] < previous)
                or any(a["entry_decision_id"] != e["entry_decision_id"] or a["quantity"] <= 0
                       or a["quantity"] % e["lot_size"] for a in sales)):
            raise ValueError(f"Incorrect first trade, lots or overlapping positions: {e['position_id']}")
        previous = sales[-1]["exit_time"]
        require_equal(e["initial_stop"], price-12, "BSL")
        require_equal(e["daily_remaining"], 15000+realized, "Remaining daily allowance")
        require_equal(e["daily_net_before"], realized, "Prior realized P&L")
        require_equal(e["per_trade_budget"], 30000, "Trade budget")
        if not reference:
            zone, normal = e["zone"], e["ordinary_lots"]
            ceiling = e["zone_lots"]
            if (zone not in ("FIRST", "A", "B", "C") or (zone == "FIRST") != (i == 0)
                    or lots > ceiling or (zone == "C" and ceiling > normal // 2)
                    or (zone in ("FIRST", "B") and ceiling != normal)
                    or (zone == "A" and (ceiling < normal or (not reserve and ceiling != normal)))):
                raise ValueError(f"Invalid zone allocation: {e['position_id']}")
            adverse = max(Decimal(0), Decimal(str(price))-13)
            fees = float(round_trip_cost(qty, Decimal(str(price)), adverse, decimal_rates(risk)))
            loss = (price-float(adverse))*qty + fees
            used = max(0., price*qty + fees - 300000)
            limit = min(30000, 15000+realized, 15000 if zone == "C" else 30000)
            require_equal(e["zone_risk_budget"], limit, "Zone risk budget")
            require_equal(e["sizing_loss"], loss, "Buffered loss")
            require_equal(e["zone_reserve_used"], used, "Reserve usage")
            if loss > limit+1e-5 or used > (reserve if zone == "A" else 0)+1e-5:
                raise ValueError("Position exceeded risk or reserve entitlement")
        fees = order_costs(price*qty, risk, is_buy=True)["total_costs"]
        for sale in sales:
            fees += order_costs(sale["exit_price"]*sale["quantity"], risk, is_buy=False)["total_costs"]
            require_equal(sale["gross_pnl"], (sale["exit_price"]-price)*sale["quantity"], "Gross P&L")
            require_equal(sale["net_pnl"], sale["gross_pnl"]-sale["fees"], "Net P&L")
            realized += sale["net_pnl"]
        require_equal(fsum(a["fees"] for a in sales), fees, "Charges")
    for k in ("gross_pnl", "net_pnl", "fees"):
        require_equal(s[k], fsum(a[k] for a in legs), k)
    require_equal(s["daily_remaining_end"], 15000+realized, "Closing daily allowance")


def reference_data(n, src):
    record = review.checkpoint(BASE, e23.PROTECTED, n)
    if batch.file_hash(record) != src["reference_sha256"]:
        raise ValueError(f"Changed E1 record: {record}")
    data = review.read(record)
    old = historical_config(src["path"])
    e1.verify(data, old, src, record.parents[1] / "Workbooks")
    audit(data, old, src, reference=True)
    return data


def plan():
    if batch.file_hash(BASE / "plan.json") != e23.PLAN_SHA:
        raise ValueError("Unexpected E1 plan")
    archived, current = review.read(BASE / "plan.json"), e1.plan()
    for k in ("sources", "rules", "exit_csv_sha256"):
        if current[k] != archived[k]:
            raise ValueError(f"Current {k} differ from protected E1")
    sources = current["sources"]
    hashes = sha256()
    count = 0
    for n, src in enumerate(sources, 1):
        src["reference_sha256"] = batch.file_hash(review.checkpoint(BASE, e23.PROTECTED, n))
        hashes.update(src["reference_sha256"].encode())
        base = reference_data(n, src)
        s, = base["sessions"]
        count += s["accepted_entries"]
        src.update(ticks=s["ticks"], last_tick=s["last_tick"])
    if hashes.hexdigest() != E1_RECORDS or count != 977:
        raise ValueError("Unexpected E1 protected reference")
    first = sources[0]["path"]
    configs = {k: batch.calculate_config_hash(build_case(first, k)) for k in CASES}
    code = sha256(current["code_sha256"].encode())
    for filename in (__file__, report.__file__, e23.__file__):
        code.update(Path(filename).read_bytes())
    return dict(study="F1", cases=CASES, config_hashes=configs, code_sha256=code.hexdigest(),
                rules=current["rules"], exit_csv_sha256=current["exit_csv_sha256"], sources=sources,
                reference=str(BASE / e23.PROTECTED), reference_plan_sha256=e23.PLAN_SHA,
                reference_checkpoints_sha256=E1_RECORDS, labels=report.label_source(BASE),
                zone_policy=config_to_json_dict(build_case(first, ZERO))["risk"]["zone_sizing"])


def replay(cfg, src, rules, books, case):
    data = batch.replay(cfg, src, rules, books, 0)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = e1.read_decisions(books / s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Workbook and decision ticks differ")
    s.update(side=src["side"], study_id=src["study_id"], policy=case,
             file_apple_protection=cfg["file_apple_protection"])
    s["evidence_sha256"] = review.checksum(data)
    return data


def verify(data, cfg, src, rules, books, case):
    s, = data["sessions"]
    unsigned = dict(data, sessions=[{k: v for k, v in s.items() if k != "evidence_sha256"}])
    book = books / s["workbook"]
    if (s["policy"] != case or s["case_id"] != "FILE_PAPER"
            or s["config_hash"] != batch.calculate_config_hash(cfg)
            or s["evidence_sha256"] != review.checksum(unsigned)
            or s["source_sha256"] != src["sha256"] or (s["ticks"], s["last_tick"]) != (src["ticks"], src["last_tick"])
            or any(s[k+"_rules_sha256"] != v for k, v in rules.items())
            or book.parent != books or batch.file_hash(book) != s["workbook_sha256"]):
        raise ValueError(f"Changed or incomplete F1 evidence for {case}: {book}")
    audit(data, cfg, src)


def execute(root, n, src, case, rules, exit_hash):
    # No shared engine, logger, or output workbook between concurrent cases.
    record = review.checkpoint(root, case, n)
    books = root / case / "Workbooks"
    books.mkdir(parents=True, exist_ok=True)
    cfg = build_case(src["path"], case)
    if batch.file_hash(rules_path(cfg)) != exit_hash or batch.file_hash(src["path"]) != src["sha256"]:
        raise ValueError("Exit rules or recording changed")
    data = replay(cfg, src, rules, books, case)
    verify(data, cfg, src, rules, books, case)
    record.parent.mkdir(exist_ok=True)
    batch.save_json(record, data)
    gc.collect()
    return data["sessions"][0]["accepted_entries"]


def setup_logging():
    logging.basicConfig(level=logging.INFO, handlers=[logging.NullHandler()])
    logging.getLogger().setLevel(logging.INFO)


def worker_init():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    setup_logging()


def pending(root, manifest):
    jobs = []
    for n, src in enumerate(manifest["sources"], 1):
        for case in CASES:
            record = review.checkpoint(root, case, n)
            if record.is_file():
                verify(review.read(record), build_case(src["path"], case), src, manifest["rules"],
                       root / case / "Workbooks", case)
            else:
                jobs.append((n, src, case))
    return jobs


def run(root, manifest, jobs, workers, stopping):
    total = len(manifest["sources"])*len(CASES)
    started = monotonic()
    # Run directly in this process on laptops. Keep the Ctrl+C handler active.
    if jobs:
        if workers == 1:
            setup_logging()
        with (nullcontext() if workers == 1 else
              ProcessPoolExecutor(max_workers=workers, initializer=worker_init)) as pool:
            for i in range(0, len(jobs), workers):
                if stopping():
                    return False
                group = jobs[i:i+workers]
                print("Running " + ", ".join(f"{n:03} {c} {Path(s['path']).name}" for n,s,c in group), flush=True)
                tasks = [(root, n, s, c, manifest["rules"], manifest["exit_csv_sha256"]) for n, s, c in group]
                if pool is None:
                    counts = [execute(*tasks[0])]
                else:
                    futures = [pool.submit(execute, *task) for task in tasks]
                    counts = [f.result() for f in futures]
                done = i+len(group)
                left = len(jobs)-done
                eta = (monotonic()-started)*left/done/60
                print(f"Saved {total-left}/{total} | positions {counts} | estimated {eta:.0f} min left", flush=True)
    if stopping():
        return False
    if review.read(root / "plan.json") != manifest or plan() != manifest or pending(root, manifest):
        raise ValueError("Inputs, settings or results changed before packaging")
    report.package(root, manifest, reference_data, ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--workers", type=int, choices=(1, 2), default=1,
                        help="Sequential by default. Use 2 to opt into parallel replays.")
    parser.add_argument("--check", action="store_true", help="Verify only. No writes or replays")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume-latest", action="store_true")
    group.add_argument("--resume", type=Path)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print(f"No unfinished Gate F1 run in {output}. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root / ARCHIVE).is_file() and not args.check:
            print("F1 already complete.")
            return
    print("Validating E1 recordings, rules, workbooks and protected positions...", flush=True)
    manifest = plan()
    if root and review.read(root / "plan.json") != manifest:
        raise ValueError("Sources, code, settings or reference changed. Refusing to mix runs.")
    count = len(manifest["sources"])
    print(f"F1 | {count} recordings | E1 protected reused | {2*count} FILE_PAPER replays")
    print("INR 300,000 ordinary | 0 vs 100,000 reserve | daily 15,000 | per trade 30,000 | first cap 2")
    if root is None and not args.check:
        root = output / datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root / "plan.json", manifest)
    jobs = pending(root, manifest) if root else []
    if root:
        print(f"Run folder: {root} | verified {2*count-len(jobs)}/{2*count} | {len(jobs)} remaining", flush=True)
    if args.check:
        print("Preflight passed. No replays started.")
        return
    print("Sequential | one replay at a time" if args.workers == 1 else "Parallel | two workers", flush=True)
    stop = False

    def pause(*_):
        nonlocal stop
        stop = True
        print("Pause requested. Finishing active sessions and saving checkpoints.", flush=True)

    previous = signal.signal(signal.SIGINT, pause)
    try:
        if not run(root, manifest, jobs, args.workers, lambda: stop):
            print("Paused. Use --resume-latest to continue.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
