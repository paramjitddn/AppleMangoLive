"""Gate F3.4A. Sequential, resumable FILE_PAPER comparison of two PARENT screens."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import gc
from hashlib import sha256
from pathlib import Path
import signal

from myQuant.core.transaction_costs import affordable_lots, decimal_rates
from myQuant.tools import gate_f22 as archive, gate_f34a_rules as rules, gate_f34a_report as report
from myQuant.tools.gate_f1 import batch, e1, review
from myQuant.tools.gate_f34a_rules import BASE, CASES, E, F, PARENT, action, build_case, f1

OUTPUT = f1.OUTPUT.parent / "GateF34A"
ARCHIVE = "GateF34A_analysis.zip"
CATALOG = Path(__file__).with_name("gate_f34a_parent.csv")
IST = timezone(timedelta(hours=5, minutes=30))


def historical_config(path):
    # F1 predates the asynchronous F3.2 display. Compare every other field
    # with the signed F1 configuration. Never use this projection to replay.
    cfg = f1.config_to_json_dict(build_case(path, BASE))
    cfg["risk"]["zone_sizing"].pop("f32_observation", None)
    return cfg


def code_hash():
    digest = sha256(e1.code_hash().encode())
    for filename in (f1.__file__, f1.report.__file__, archive.__file__, __file__,
                     rules.__file__, report.__file__, CATALOG):
        digest.update(Path(filename).read_bytes())
    return digest.hexdigest()


def inventory():
    grouped = defaultdict(list)
    with CATALOG.open(encoding="utf-8-sig", newline="") as file:
        for row in csv.DictReader(file):
            grouped[row["record"]].append(row)
    seen, result = set(), []
    for rec, rows in grouped.items():
        item = rows[0]
        path = f1.OUTPUT.parent / item["relative_path"]
        digest = batch.file_hash(path)
        if digest in seen or any(r["sha256"] != digest or r["relative_path"] != item["relative_path"]
                                for r in rows):
            raise ValueError(f"Duplicate or changed study source: {path}")
        seen.add(digest)
        stream = rules.quotes(dict(path=str(path)))
        for r in rows:
            tick = int(r["tick"])
            now = datetime.fromtimestamp(stream[0][tick-1]/rules.SECOND, IST)
            info = rules.from_csv(stream, tick, now.isoformat(), float(r["price"]),
                                  rules.PARAMS, delta=int(r["momentum_delta"]))
            # Archived outcomes are retained solely for comparison. Neither
            # this table nor these tick IDs are supplied to the strategy.
            result.append(dict(record=rec, source=item["source"], engine_tick=tick,
                timestamp=now.isoformat(), entry_price=float(r["price"]),
                historical_points=float(r["gross_points"]), outcome=r["outcome"],
                source_sha256=digest, source_file=path.name, **info))
    positive = [r for r in result if (r["move180"] or 0)>0 and (r["move30"] or 0)>0]
    counts = Counter(r["outcome"] for r in positive)
    if (len(positive) != 110 or (counts["slow"], counts["cts2"], counts["mat"]) != (26,11,7)
            or len(seen) != 93 or len({(r["record"], r["engine_tick"]) for r in result}) != 163
            or len(result) != 163 or Counter(r["signal"] for r in result) != {E:4, F:3, None:156}):
        raise ValueError("F3.3E/F screens did not reproduce the reviewed 163 entries")
    return result


def manifest():
    path = archive.REFERENCE/"plan.json"
    if batch.file_hash(path) != archive.PLAN_HASH:
        raise ValueError("Unrecognized F1 plan")
    old, now = review.read(path), e1.plan()
    srcs = old["sources"]
    if (len(srcs) != 176 or any(old[k] != now[k] for k in ("rules", "exit_csv_sha256"))
            or any(any(a[k] != v for k,v in b.items())
                   for a,b in zip(srcs, now["sources"], strict=True))
            or batch.calculate_config_hash(historical_config(srcs[0]["path"])) != old["config_hashes"][BASE]):
        raise ValueError("F1 configuration, source or rules changed")
    for n, src in enumerate(srcs, 1):
        src.update(record=f"E{n}", source="E1")
    print("Checking the 163 PARENT entries in 93 recordings...", flush=True)
    ledger = inventory()
    affected = {r["record"] for r in ledger if r["signal"]}
    with CATALOG.open(encoding="utf-8-sig", newline="") as file:
        extra = {r["record"]:r for r in csv.DictReader(file)
                 if r["source"] != "E1" and r["record"] in affected}
    for rec, row in sorted(extra.items()):
        path = f1.OUTPUT.parent / row["relative_path"]
        if not path.stem.upper().endswith(("C", "P")):
            raise ValueError(f"Cannot infer option side for {path}")
        srcs.append(dict(record=rec, source=row["source"], path=str(path), sha256=row["sha256"],
                         side=path.stem[-1].upper()+"E", study_id=len(srcs)+1))
    if len(affected) != 6 or len(extra) != 4 or len(set(s["sha256"] for s in srcs)) != len(srcs):
        raise ValueError("Unexpected affected recordings or overlapping sources")
    return dict(study="F3.4A", code_sha256=code_hash(), sources=srcs, ledger=ledger,
                cases={c:batch.calculate_config_hash(build_case(srcs[0]["path"], c)) for c in CASES},
                parameters=f1.config_to_json_dict(build_case(srcs[0]["path"], CASES[1]))["gate_f34a"],
                policies={k:list(v) for k,v in rules.ACTIONS.items()}, rules=old["rules"],
                exit_csv_sha256=old["exit_csv_sha256"], reference=str(archive.REFERENCE),
                reference_plan=archive.PLAN_HASH, reference_records=archive.RECORDS)


def parent_fills(data):
    return [e for e in data["entry_sizing"] if e["entry_rule"] == PARENT and not e["first_trade"]]


def attach_baseline(data, src, ledger):
    rows = {r["engine_tick"]:r for r in ledger if r["record"] == src["record"]}
    entries = parent_fills(data)
    if (sorted(rows) != [e["entry_tick"] for e in entries]
            or any(r["source_sha256"] != src["sha256"] for r in rows.values())
            or any(d["entry_rule"] == PARENT and (d["allowed"] != d["executed"]
                   or d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT") for d in data["decisions"])):
        raise ValueError(f"Baseline PARENT decisions differ from inventory for {src['record']}")
    data["parent_decisions"] = []
    for e in entries:
        row = rows[e["entry_tick"]]
        if row["entry_price"] != e["entry_price"] or e["zone"] != "B":
            raise ValueError("Baseline PARENT price or zone differs")
        data["parent_decisions"].append(dict(row, action="keep", entry_decision_id=e["entry_decision_id"]))


def references(plan):
    digest = sha256()
    refs = {}
    for n, src in enumerate(plan["sources"], 1):
        if src["source"] != "E1":
            continue
        path = review.checkpoint(archive.REFERENCE, BASE, n)
        digest.update(batch.file_hash(path).encode())
        data = review.read(path)
        f1.verify(data, historical_config(src["path"]), src, plan["rules"], path.parents[1]/"Workbooks", BASE)
        attach_baseline(data, src, plan["ledger"])
        refs[n] = data
        if n % 50 == 0:
            print(f"Verified F1 {n}/176", flush=True)
    if (digest.hexdigest() != plan["reference_records"]
            or sum(len(d["entry_sizing"]) for d in refs.values()) != 977):
        raise ValueError("F1 evidence changed")
    return refs


def difference(data, case):
    # A replay may introduce new BUYs, including further PARENT vetoes.
    # Reuse a path only if every decision would get the same action.
    return next((r for r in data["parent_decisions"] if action(case, r["signal"]) != r["action"]), None)


def replay(cfg, src, hashes, books, case):
    if case == BASE:
        return f1.replay(cfg, src, hashes, books, case)
    data = batch.replay(cfg, src, hashes, books, 0,
                        before_session=rules.install, after_session=rules.collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = e1.read_decisions(books/s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Sizing and funnel ticks differ")
    s.update(side=src["side"], study_id=src["study_id"], policy=case, file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    return data


def audit(data, cfg, src, baseline):
    case = cfg["gate_f34a"]["case"]
    rows = data["parent_decisions"]
    expected = difference(baseline, case)
    changed = next((r for r in rows if r["action"] != "keep"), None)
    if not expected or not changed or (expected["engine_tick"], expected["signal"]) != (
            changed["engine_tick"], changed["signal"]):
        raise ValueError("First intervention does not match baseline")
    def prefix(d):
        return [(e["entry_tick"],e["entry_rule"],e["entry_price"],e["quantity"])
                for e in d["entry_sizing"] if e["entry_tick"] < expected["engine_tick"]]
    if prefix(data) != prefix(baseline):
        raise ValueError("Session diverged before first intervention")
    decisions = {d["entry_decision_id"]:d for d in data["decisions"]}
    fills = {e["entry_decision_id"]:e for e in parent_fills(data)}
    observed = {r["entry_decision_id"] for r in rows}
    if (len(observed) != len(rows) or len(decisions) != len(data["decisions"])
            or not set(fills).issubset(observed)
            or any(d["reason"] in (rules.BLOCK+E, rules.BLOCK+F) and k not in observed
                   for k,d in decisions.items())):
        raise ValueError("Missing or duplicate PARENT decisions")
    stream = rules.quotes(src)
    for r in rows:
        k = r["entry_decision_id"]
        d = decisions[k]
        if d["engine_tick"] != r["engine_tick"] or d["entry_rule"] != PARENT:
            raise ValueError("PARENT decision mismatch")
        check = rules.from_csv(stream, r["engine_tick"], r["timestamp"], r["entry_price"], cfg["gate_f34a"])
        if check.get("momentum_delta") != r.get("momentum_delta") and check.get("move180",0) >= 0:
            # The strategy's four-score delta is immaterial to a positive path.
            check["momentum_delta"] = r["momentum_delta"]
        if any(r[name] != value for name,value in check.items()) or r["action"] != action(case, check["signal"]):
            raise ValueError(f"Unreconciled decision at {src['record']}/{r['engine_tick']}")
        if r["action"] == "avoid":
            if d["reason"] != rules.BLOCK+r["signal"] or k in fills or d["allowed"] or d["executed"]:
                raise ValueError("Veto did not block BUY")
        elif k not in fills:
            if d["allowed"] or d["executed"] or d["reason"] != "ZONE_SIZE_BELOW_ONE_LOT":
                raise ValueError("Unexpected unfilled PARENT permission")
        else:
            e = fills[k]
            reduced = r["action"] == "reduce"
            ceiling = e["ordinary_lots"]
            if reduced:
                price = Decimal(str(e["entry_price"]))
                ceiling = affordable_lots(ceiling//2, e["lot_size"], price, max(Decimal(0), price-13),
                    decimal_rates(cfg["risk"]), cash=Decimal("300000"),
                    risk_budget=Decimal(str(e["zone_risk_budget"])))
            if (e["zone"] != ("C" if reduced else "B") or e["zone_lots"] != ceiling
                    or e["final_lots"] != min(e["approved_lots"], e["zone_lots"])):
                raise ValueError("Unexpected PARENT sizing")


def verify(data, cfg, src, plan, books, case, baseline):
    s, = data["sessions"]
    # Extra recordings have no archived full F1 session. Their audited
    # baseline establishes the end tick for every subsequent policy.
    reference = (baseline or data)["sessions"][0]
    expected = dict(src, ticks=reference["ticks"], last_tick=reference["last_tick"])
    f1.verify(data, cfg, expected, plan["rules"], books, case)
    if case == BASE:
        attach_baseline(data, src, plan["ledger"])
    else:
        audit(data, cfg, src, baseline)


def run(root, plan, refs, *, stopping=lambda:False):
    results = {c:{} for c in CASES}
    saved = fresh = 0
    for n, src in enumerate(plan["sources"], 1):
        paths = {}
        if n in refs:
            paths[BASE] = (BASE, refs[n])
        for case in CASES:
            if stopping():
                return False
            record = review.checkpoint(root, case, n)
            shared = next((item for item in paths.values() if difference(item[1], case) is None), None)
            if shared:
                if record.exists():
                    raise ValueError(f"Unexpected checkpoint {record}")
                paths[case] = shared
                continue
            cfg = build_case(src["path"], case)
            books = record.parents[1]/"Workbooks"
            base = paths[BASE][1] if BASE in paths else None
            if record.is_file():
                data = review.read(record)
                verify(data, cfg, src, plan, books, case, base)
                saved += 1
                print(f"Verified saved {src['record']} {case}", flush=True)
            else:
                if (batch.file_hash(src["path"]) != src["sha256"]
                        or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
                    raise ValueError("Recording or exit rules changed")
                books.mkdir(parents=True, exist_ok=True)
                print(f"Running {src['record']} {case} | {Path(src['path']).name}", flush=True)
                data = replay(cfg, src, plan["rules"], books, case)
                verify(data, cfg, src, plan, books, case, base)
                record.parent.mkdir(exist_ok=True)
                # The additional baseline's reconstructed rows are derived,
                # never added to the original signed F1 payload.
                signed = data if case != BASE else {k:v for k,v in data.items() if k!="parent_decisions"}
                batch.save_json(record, signed)
                fresh += 1
                print(f"Saved {src['record']} {case} | {saved+fresh} checkpoints | "
                      f"{data['sessions'][0]['elapsed_seconds']:.1f}s", flush=True)
                gc.collect()
            paths[case] = (case, data)
        for case,item in paths.items():
            results[case][n] = item
    if stopping():
        return False
    if (review.read(root/"plan.json") != plan or code_hash() != plan["code_sha256"]
            or any(batch.file_hash(src["path"]) != src["sha256"] for src in plan["sources"])):
        raise ValueError("Plan, code or sources changed during replay")
    print(f"Packaging {len(plan['sources'])*4} full sessions | {fresh} new, {saved} resumed, "
          f"{len(plan['sources'])*4-fresh-saved} reused", flush=True)
    report.package(root, results, plan, ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true", help="Read-only preflight, no engine runs")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", type=Path)
    group.add_argument("--resume-latest", action="store_true")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print("No unfinished Gate F3.4A run. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root/ARCHIVE).is_file():
            print("This run is complete.")
            return
    print("Gate F3.4A | sequential FILE_PAPER | checking archive and study inputs...", flush=True)
    plan = manifest()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Plan, inputs, rules or code changed. Refusing to mix runs.")
    refs = references(plan)
    print("Verified 176 archived F1 sessions and 977 entries.", flush=True)
    for rec in sorted({r["record"] for r in plan["ledger"] if r["signal"]}):
        flags = [f"{r['signal']} at tick {r['engine_tick']}" for r in plan["ledger"]
                 if r["record"]==rec and r["signal"]]
        print(f"{rec} | {', '.join(flags)}")
    if args.check:
        print("Verified 176 F1 sessions. Six affected recordings, four require ordinary baselines. "
              "Expected 17 engine runs before any saved work or new signals. No files written.")
        return
    if root is None:
        root = output/datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root/"plan.json", plan)
    print(f"Run folder: {root}\nSequential processing, approximately 17 fresh replays before reuse of saved work."
          "\nPress Ctrl+C once to pause after the active session.", flush=True)
    f1.setup_logging()
    stop = False
    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Finishing the session and saving its checkpoint.", flush=True)
    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, plan, refs, stopping=lambda:stop):
            print("Paused. Resume with --resume-latest.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
