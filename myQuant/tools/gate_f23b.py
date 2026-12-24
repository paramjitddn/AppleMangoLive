"""Gate F2.3B. Sequential FILE_PAPER replays with verified F1 and F2.2 reuse."""
import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import gc
from hashlib import sha256
from pathlib import Path
import signal
from time import monotonic

from myQuant.core.transaction_costs import affordable_lots, decimal_rates, round_trip_cost
from myQuant.tools import gate_f22 as old, gate_f23b_rules as rules, gate_f23b_report as report
from myQuant.tools.gate_f22 import f1, e1, review, batch, require_equal
from myQuant.tools.gate_f23b_rules import BASE, F2B, A, B, CASES, build_case, fraction

OUTPUT = old.OUTPUT.parent / "GateF23B"
ARCHIVE = "GateF23B_analysis.zip"
REFERENCE = old.OUTPUT / "20261219_004546_764835"
PLAN_HASH = "9085ec2f13ba4df8882a89fb1661eb9fef7573b41941133b14d9f808778b5d8f"
# Ordered F2A then F2B checkpoints, sorted by recording within each policy.
RECORDS = "f1b5353cac663a75df138b66636a5e33c3ff763ec4780091f094c613b1c170ab"


def manifest():
    path = REFERENCE / "plan.json"
    prior = old.manifest()
    if batch.file_hash(path) != PLAN_HASH or review.read(path) != prior:
        raise ValueError("F2.2 plan, code, inputs or settings differ from the reviewed run")
    digest = sha256(prior["code_sha256"].encode())
    for file in (__file__, rules.__file__, report.__file__):
        digest.update(Path(file).read_bytes())
    configs = {c: build_case(prior["sources"][0]["path"], c) for c in (A, B)}
    spec = f1.config_to_json_dict(configs[A])["gate_f23b"]
    del spec["case"]
    cases = {c: prior["cases"][c] for c in (BASE, F2B)}
    cases.update({c: batch.calculate_config_hash(cfg) for c, cfg in configs.items()})
    return dict(study="F2.3B", cases=cases, parameters=spec, code_sha256=digest.hexdigest(),
                f22=str(REFERENCE), f22_plan=PLAN_HASH, f22_records=RECORDS,
                **{k: prior[k] for k in ("reference", "reference_plan", "reference_records",
                                        "sources", "rules", "exit_csv_sha256")})


def references(plan):
    # Each archived F2B session can originate in F1, F2A or F2B. Follow the
    # actual F2A path in case removal of a BUY created a new sizing opportunity.
    base = old.baseline(plan)
    result, counts = {}, Counter()
    digests = {old.A: [], old.B: []}
    for n, src in enumerate(plan["sources"], 1):
        data, origin = base[n], BASE
        for case in (old.A, old.B):
            first = old.trigger(data, case)
            record = review.checkpoint(REFERENCE, case, n)
            if first is None:
                if record.exists():
                    raise ValueError(f"Unexpected F2.2 checkpoint {record}")
                continue
            digests[case].append(batch.file_hash(record))
            data = review.read(record)
            old.verify(data, old.build_case(src["path"], case), src, plan["rules"],
                       record.parents[1]/"Workbooks", first)
            origin = case
        paths = [base[n]] if data is base[n] else [base[n], data]
        rules.enrich(paths, src, plan["parameters"])
        result[n] = {BASE: (BASE, base[n]), F2B: (origin, data)}
        counts[origin] += 1
    digest = sha256("".join(digests[old.A]+digests[old.B]).encode()).hexdigest()
    if digest != plan["f22_records"]:
        raise ValueError("F2.2 archived evidence changed")
    persistent = [r for data in base.values() for r in data["apple_decisions"] if r["cohort"] == "persistent"]
    if len(persistent) != 19 or sum(r["exhaustion"] is True for r in persistent) != 3:
        raise ValueError("F2.3A persistent-recovery screen did not reproduce")
    print(f"F2B origins verified: {dict(counts)} | 3 of 19 persistent entries flagged", flush=True)
    return result


def difference(data, source, target, spec):
    # Agreement is required for every eligible decision, including zero-lot skips.
    return next((r for r in data["apple_decisions"]
                 if fraction(source, r, spec) != fraction(target, r, spec)), None)


def reuse(paths, target, spec):
    # Try F1 first. A 50% exception can exactly reproduce the original F1 path.
    for source, (origin, data) in paths.items():
        if difference(data, source, target, spec) is None:
            return origin, data
    return None


def replay(cfg, src, hashes, books):
    data = batch.replay(cfg, src, hashes, books, 0,
                        before_session=rules.install, after_session=rules.collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = e1.read_decisions(books/s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Decision and sizing ticks differ")
    s.update(side=src["side"], study_id=src["study_id"], policy=cfg["gate_f23b"]["case"],
             file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    return data


def audit(data, cfg, src, first):
    # Reuse F1's common checks (fills, one slot, costs, TP1/2, first trade,
    # realized risk). Replace its fixed 50% zone check with the exact ceiling.
    f1.audit(data, cfg, src, reference=True)
    spec, rates = cfg["gate_f23b"], decimal_rates(cfg["risk"])
    case = spec["case"]
    rows = data["apple_decisions"]
    obs = {r["entry_decision_id"]: r for r in rows}
    decisions = {r["entry_decision_id"]: r for r in data["decisions"]}
    if len(obs) != len(rows) or len(decisions) != len(data["decisions"]):
        raise ValueError("Repeated decision ID")
    actual = difference(data, A if case == B else BASE, case, spec)
    if not actual or any(actual[k] != first[k] for k in ("engine_tick", "cohort", "hits")):
        raise ValueError("First graduated intervention changed")
    for k in ("progress", "efficiency"):
        require_equal(actual[k], first[k], k)
    times, prices, atrs = rules.quotes(src)
    for key, row in obs.items():
        d = decisions[key]
        tick = row["engine_tick"]
        if (tick != d["engine_tick"] or d["entry_rule"] != e1.APPLE or
                not (d["executed"] and d["allowed"] or
                     not d["executed"] and not d["allowed"] and d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT")):
            raise ValueError("Unexpected APPLE permission")
        # Independently reconstruct from the raw CSV prefix, never later quotes.
        arrays = (times[:tick].tolist(), prices[:tick].tolist(), atrs[:tick].tolist())
        if row["efficiency"] != d["efficiency_180s"]:
            raise ValueError("Incorrect recovery efficiency")
        check = rules.observe(spec, *arrays, row["efficiency"])
        if check["cohort"] == "persistent":
            check.update(rules.metrics(spec, *arrays))
        for name, value in check.items():
            if isinstance(value, float):
                require_equal(row[name], value, name)
            elif row[name] != value:
                raise ValueError(f"Changed APPLE measurement {name}")
        if row["applied_fraction"] != fraction(case, check, spec):
            raise ValueError("Unexpected sizing fraction")
    for i, e in enumerate(data["entry_sizing"]):
        row = obs.get(e["entry_decision_id"])
        if bool(row) != (i > 0 and e["entry_rule"] == e1.APPLE):
            raise ValueError("Missing or extra APPLE measurement")
        zone, normal, qty = e["zone"], e["ordinary_lots"], e["quantity"]
        if (zone not in ("FIRST", "A", "B", "C") or (zone == "FIRST") != (i == 0)
                or row and row["cohort"] in ("absent", "persistent", "intermittent") and zone != "C"):
            raise ValueError("Unexpected sizing zone")
        limit = min(e["daily_remaining"], 15000 if zone == "C" else 30000)
        price = Decimal(str(e["entry_price"]))
        adverse = max(Decimal(0), price-13)
        cap = normal
        if zone == "C":
            part = row["applied_fraction"] if row else spec["default_fraction"]
            cap = affordable_lots(int(normal*part), e["lot_size"], price, adverse, rates,
                                  cash=Decimal("300000"), risk_budget=Decimal(str(limit)))
        if (e["zone_lots"] != cap or e["final_lots"] != min(cap, e["approved_lots"])
                or e["zone_reserve_used"] != 0):
            raise ValueError("Wrong lot allocation")
        fees = round_trip_cost(qty, price, adverse, rates)
        loss = (price-adverse)*qty+fees
        require_equal(e["sizing_loss"], float(loss), "Buffered loss")
        require_equal(e["zone_risk_budget"], limit, "Zone risk budget")
        if loss > Decimal(str(limit))+Decimal("0.00001") or price*qty+fees > 300000:
            raise ValueError("Cash or risk exceeded")


def verify(data, cfg, src, hashes, books, first):
    s, = data["sessions"]
    unsigned = dict(data, sessions=[{k:v for k,v in s.items() if k != "evidence_sha256"}])
    book = books / s["workbook"]
    if (s["evidence_sha256"] != review.checksum(unsigned) or book.parent != books
            or not book.is_file() or batch.file_hash(book) != s["workbook_sha256"]
            or s["policy"] != cfg["gate_f23b"]["case"] or s["case_id"] != "FILE_PAPER"
            or s["config_hash"] != batch.calculate_config_hash(cfg)
            or any(s[k+"_rules_sha256"] != v for k,v in hashes.items())
            or (s["source_sha256"], s["ticks"], s["last_tick"]) !=
               (src["sha256"], src["ticks"], src["last_tick"])
            or (s["zone_sizing"], s["special_reserve"], s["sizing_distance_points"],
                s["zone_c_fraction"]) != (True, 0, 13, .5)):
        raise ValueError(f"Changed or incomplete F2.3B evidence for {book}")
    audit(data, cfg, src, first)


def run(root, plan, refs, *, check=False, stopping=lambda: False):
    results = {c: {} for c in CASES}
    started = monotonic()
    spec = plan["parameters"]
    saved = fresh = pending = conditional = 0
    seconds = 0.
    for n, src in enumerate(plan["sources"], 1):
        paths = dict(refs[n])
        for case in (A, B):
            if stopping():
                return False
            record = review.checkpoint(root, case, n) if root else None
            shared = reuse(paths, case, spec)
            if shared:
                if record and record.exists():
                    raise ValueError(f"Unexpected checkpoint {record}")
                paths[case] = shared
                continue
            previous = BASE if case == A else A
            first = difference(paths[previous][1], previous, case, spec)
            cfg = build_case(src["path"], case)
            books = record.parents[1]/"Workbooks" if record else None
            if record and record.is_file():
                data = review.read(record)
                verify(data, cfg, src, plan["rules"], books, first)
                saved += 1
            elif check:
                pending += 1
                seconds += paths[previous][1]["sessions"][0]["elapsed_seconds"]
                conditional += int(case == A)
                print(f"Pending {n:03} {case} | first difference tick {first['engine_tick']}")
                break
            else:
                if (batch.file_hash(src["path"]) != src["sha256"]
                        or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
                    raise ValueError("Changed recording or exit rules")
                print(f"Recording {n:03}/{len(refs)} | {case} | {Path(src['path']).name} | "
                      f"first difference tick {first['engine_tick']}", flush=True)
                books.mkdir(parents=True, exist_ok=True)
                data = replay(cfg, src, plan["rules"], books)
                verify(data, cfg, src, plan["rules"], books, first)
                record.parent.mkdir(exist_ok=True)
                batch.save_json(record, data)
                fresh += 1
                print(f"Saved {case} {n:03} | {fresh+saved} verified replays | "
                      f"{data['sessions'][0]['elapsed_seconds']:.1f}s | "
                      f"{(monotonic()-started)/60:.1f} min this run", flush=True)
                gc.collect()
            paths[case] = case, data
        for case, item in paths.items():
            results[case][n] = item
    if check:
        print(f"{saved} verified checkpoints, {pending} required replays (~{seconds/60:.0f} min at "
              f"archived speed), plus up to {conditional} if A changes a later B decision. "
              "No replays started or output written.")
        return True
    if stopping():
        return False
    if review.read(root/"plan.json") != plan or manifest() != plan:
        raise ValueError("Inputs or settings changed before packaging")
    print(f"Packaging {len(refs)*len(CASES)} results from {saved+fresh} replays and verified reuse.",
          flush=True)
    report.package(root, results, plan, ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only preflight")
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
            print(f"No unfinished Gate F2.3B run in {output}. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root/ARCHIVE).is_file() and not args.check:
            print("Gate F2.3B already complete.")
            return
    print("Gate F2.3B | sequential FILE_PAPER | checking F1 and F2.2...", flush=True)
    plan = manifest()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Code, records, settings or rules changed. Refusing to mix results.")
    refs = references(plan)
    if args.check:
        run(root, plan, refs, check=True)
        return
    if root is None:
        root = output/datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root/"plan.json", plan)
    print(f"Run folder: {root}\nCtrl+C once pauses after the active recording.", flush=True)
    f1.setup_logging()
    stop = False

    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Finishing the active recording and checkpoint.", flush=True)

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, plan, refs, stopping=lambda: stop):
            print("Paused. Use --resume-latest to continue.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
