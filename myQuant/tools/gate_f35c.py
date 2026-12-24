"""Gate F3.5C. Sequential protected FILE_PAPER comparison of PARENT reserve policies."""
import argparse
from datetime import datetime
import gc
from hashlib import sha256
from pathlib import Path
import signal

from myQuant.tools import gate_f35c_rules as policy, gate_f35c_report as report
from myQuant.tools.gate_f34c import gate, batch, f1, review
from myQuant.tools.gate_f35c_rules import BASE, A, B, C, CASES, PARENT, build_case, prior, rules

OUTPUT = gate.OUTPUT.parent / "GateF35C"
ARCHIVE = "GateF35C_analysis.zip"
CORRECTION = prior.OUTPUT / "20261220_170603_413398"
# Ordered SHA256 of the 180 reviewed session JSON digests. F34B and F34C
# coincide on the three paths with only F33E interventions.
PROTECTED = {"E108": rules.C, "E150": rules.B, "D11": prior.CASE,
             "D20": rules.B, "D30": rules.C, "W68": rules.B}
RECORDS = "043fbb9f55c4a67a32043a7c594c702af517e0829e6633eb177f4d738db4fba5"


def code_hash():
    digest = sha256(gate.code_hash().encode())
    for filename in (prior.__file__, policy.__file__, report.__file__, __file__):
        digest.update(Path(filename).read_bytes())
    return digest.hexdigest()


def inspect(data, src, risk, case, *, archived=False):
    """Independent CSV reconstruction. Never expose the future or the outcome to sizing."""
    entries = gate.parent_fills(data)
    by_id = {e["entry_decision_id"]: e for e in entries}
    decisions = [d for d in data["decisions"] if d["entry_rule"] == PARENT]
    if any(d["allowed"] != d["executed"] or d["reason"] == "ZONE_SIZE_BELOW_ONE_LOT"
           for d in decisions):
        raise ValueError("Unresolved PARENT permission, cannot reuse this path")
    candidates = [d for d in decisions if d["entry_decision_id"] in by_id
                  or d["reason"].startswith(rules.BLOCK+"F33")]
    if not candidates:
        if entries or data.get("reserve_decisions"):
            raise ValueError("Missing PARENT decision")
        return []
    times, prices = rules.quotes(src)
    rows = []
    previous = None
    for d in candidates:
        tick, key = d["engine_tick"], d["entry_decision_id"]
        stamp = datetime.fromisoformat(d["timestamp"])
        price = prices[tick-1]
        row = policy.measure(times[:tick], prices[:tick], stamp, policy.PARAMS)
        if previous and previous["signal"] == rules.F and not row["signal"]:
            start = previous["engine_tick"] - 1
            if tick > start+1 and all((times[i], prices[i]) == (times[start], prices[start])
                                      for i in range(start+1, tick)):
                row["signal"] = prior.REPEAT
        row.update(engine_tick=tick, timestamp=d["timestamp"], entry_price=price,
                   entry_decision_id=key, action="avoid" if row["signal"] else "keep")
        if row["signal"] != prior.REPEAT:
            previous = row
        if row["signal"]:
            if d["reason"] != rules.BLOCK+row["signal"] or d["executed"] or key in by_id:
                raise ValueError(f"Unprotected PARENT decision {src['record']}/{tick}")
        else:
            e = by_id.pop(key)
            ordinary, funded = policy.capacity(e, risk)
            row.update(ordinary=ordinary, funded=funded)
            promote = policy.promote(case, row)
            lots = funded if promote else ordinary
            if (e["entry_price"] != price or e["entry_tick"] != tick or e["avoid_action"] != "NONE"
                    or e["zone"] != ("A" if promote else "B") or e["ordinary_lots"] != ordinary
                    or e["zone_lots"] != lots or e["final_lots"] != lots):
                raise ValueError(f"Unexpected PARENT sizing {src['record']}/{tick}")
        rows.append(row)
    if by_id or (not archived and data["reserve_decisions"] != rows):
        raise ValueError(f"Recorded PARENT decisions differ from CSV for {src['record']}")
    return rows


def difference(rows, case, other):
    return next((r for r in rows if policy.promote(case, r) != policy.promote(other, r)), None)


def references():
    """Bind the funded F1 evidence and the six protected exceptions to this run."""
    plan, _, _, _, _ = prior.inputs()
    current = gate.e1.plan()
    if (len(plan["sources"]) != 180 or any(plan[k] != current[k] for k in ("rules", "exit_csv_sha256"))
            or batch.file_hash(gate.archive.REFERENCE/"plan.json") != gate.archive.PLAN_HASH):
        raise ValueError("F3.4A or F1 sources or rules changed")
    digest = sha256()
    refs = {}
    for n, src in enumerate(plan["sources"], 1):
        path, rec = src["path"], src["record"]
        if batch.file_hash(path) != src["sha256"]:
            raise ValueError(f"Changed recording {path}")
        origin = PROTECTED.get(rec, f1.FUNDED)
        if origin == f1.FUNDED:
            checkpoint = review.checkpoint(gate.archive.REFERENCE, origin, n)
            cfg = f1.config_to_json_dict(f1.build_case(path, origin))
            # F1 predates the observation-only display, as in gate_f34a.historical_config.
            cfg["risk"]["zone_sizing"].pop("f32_observation", None)
        elif origin == prior.CASE:
            checkpoint = CORRECTION/"session.json"
            cfg = prior.protected_config(path)
        else:
            checkpoint = review.checkpoint(prior.REFERENCE, origin, n)
            cfg = gate.build_case(path, origin)
        digest.update(batch.file_hash(checkpoint).encode())
        data = review.read(checkpoint)
        s, = data["sessions"]
        if "ticks" not in src:
            src.update(ticks=s["ticks"], last_tick=s["last_tick"])
        books = checkpoint.parent/"Workbooks" if origin == prior.CASE else checkpoint.parents[1]/"Workbooks"
        f1.verify(data, cfg, src, plan["rules"], books, origin)
        risk = build_case(path, BASE)["risk"]
        if origin != f1.FUNDED and any(
                e["zone"] == "A" and policy.capacity(e, risk)[1] != e["final_lots"]
                for e in data["entry_sizing"]):
            raise ValueError(f"Other Zone A funding changes {rec}")
        data["reserve_decisions"] = inspect(data, src, risk, BASE, archived=True)
        src.update(checkpoint=str(checkpoint), origin=origin)
        refs[n] = data
        if n % 30 == 0:
            print(f"Verified {n}/180 protected sessions", flush=True)
    if digest.hexdigest() != RECORDS:
        raise ValueError("Protected archive changed")
    sources = plan["sources"]
    first = sources[0]["path"]
    manifest = dict(study="F3.5C", sources=sources, rules=plan["rules"], parameters=policy.PARAMS,
                    exit_csv_sha256=plan["exit_csv_sha256"], code_sha256=code_hash(),
                    reference_records=RECORDS, reserve=policy.RESERVE,
                    cases={c:batch.calculate_config_hash(build_case(first, c)) for c in CASES})
    return manifest, refs


def schedule(refs):
    """Initial estimate only. Every replay is checked again, including any new entries."""
    actions = {}
    for n, data in refs.items():
        rows = data["reserve_decisions"]
        paths = [BASE]
        for case in CASES[1:]:
            if all(difference(rows, case, other) for other in paths):
                paths.append(case)
        if len(paths) > 1:
            actions[n] = paths[1:]
    return actions


def replay(cfg, src, hashes, books, case):
    data = batch.replay(cfg, src, hashes, books, 0,
                        before_session=policy.install, after_session=policy.collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = gate.e1.read_decisions(books/s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Entry ticks differ from the funnel")
    s.update(side=src["side"], study_id=src["study_id"], policy=case, file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    return data


def verify(data, cfg, src, plan, books, case, base):
    f1.verify(data, cfg, src, plan["rules"], books, case)
    rows = inspect(data, src, cfg["risk"], case)
    expected = difference(base["reserve_decisions"], case, BASE)
    actual = difference(rows, case, BASE)
    if not expected or not actual or actual["engine_tick"] != expected["engine_tick"]:
        raise ValueError("First reserve intervention does not match the baseline")
    def prefix(d):
        return [(e["entry_tick"], e["entry_price"], e["entry_rule"], e["quantity"])
                for e in d["entry_sizing"] if e["entry_tick"] < expected["engine_tick"]]
    if prefix(base) != prefix(data):
        raise ValueError("Divergence before first reserve intervention")


def run(root, plan, refs, *, stopping=lambda:False):
    results = {case:{} for case in CASES}
    count = 0
    total = sum(map(len, schedule(refs).values()))
    for n, src in enumerate(plan["sources"], 1):
        base = refs[n]
        paths = {BASE:base}
        results[BASE][n] = (src["origin"], base)
        for case in CASES[1:]:
            if stopping():
                return False
            record = review.checkpoint(root, case, n)
            origin = next((c for c, data in paths.items()
                           if difference(data["reserve_decisions"], c, case) is None), None)
            if origin is not None:
                if record.exists():
                    raise ValueError(f"Unexpected checkpoint {record}")
                results[case][n] = results[origin][n]
                continue
            count += 1
            cfg = build_case(src["path"], case)
            books = record.parents[1]/"Workbooks"
            tag = f"[{count}/{total}] {case} {src['record']} | {Path(src['path']).name}"
            if record.is_file():
                data = review.read(record)
                verify(data, cfg, src, plan, books, case, base)
                print(f"Verified saved {tag}", flush=True)
            else:
                if (batch.file_hash(src["path"]) != src["sha256"]
                        or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
                    raise ValueError("Recording or exit rules changed")
                books.mkdir(parents=True, exist_ok=True)
                print(f"Running {tag}", flush=True)
                data = replay(cfg, src, plan["rules"], books, case)
                verify(data, cfg, src, plan, books, case, base)
                record.parent.mkdir(exist_ok=True)
                batch.save_json(record, data)
                print(f"Saved {tag} | {data['sessions'][0]['elapsed_seconds']:.1f}s", flush=True)
                gc.collect()
            paths[case] = data
            results[case][n] = (case, data)
    if stopping():
        return False
    if (review.read(root/"plan.json") != plan or code_hash() != plan["code_sha256"]
            or any(batch.file_hash(s["path"]) != s["sha256"] for s in plan["sources"])):
        raise ValueError("Plan, code or recordings changed during the batch")
    print(f"Packaging {len(refs)*4} policy sessions from {count} local checkpoints and shared evidence.")
    report.package(root, results, plan, ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true", help="Verify evidence and estimate work without replay")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", type=Path)
    group.add_argument("--resume-latest", action="store_true")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print("No unfinished Gate F3.5C run. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root/ARCHIVE).is_file():
            print("This run is complete.")
            return
    print("Gate F3.5C | sequential FILE_PAPER | checking the protected funded baseline...", flush=True)
    plan, refs = references()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Plan, inputs, rules or code changed. Refusing to mix runs.")
    rows = [r for data in refs.values() for r in data["reserve_decisions"] if not r["signal"]]
    actions = schedule(refs)
    counts = [sum(policy.promote(c,r) for r in rows) for c in CASES]
    print(f"{len(rows)} subsequent PARENT entries | projected top-ups {dict(zip(CASES,counts))}")
    if (len(rows), counts, len(actions)) != (93, [0,42,34,35], 34):
        raise ValueError("F3.5B population or metrics did not reproduce")
    total = sum(map(len,actions.values()))
    minutes = sum(refs[n]["sessions"][0]["elapsed_seconds"]*len(paths)
                  for n,paths in actions.items())/60
    print(f"{len(actions)} affected recordings | {total} estimated replays before saved work "
          f"({minutes:.0f} min at archived speed). Paths are rechecked after each replay.", flush=True)
    if args.check:
        print("Read-only verification complete. No replays or new files.")
        return
    if root is None:
        root = output/datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root/"plan.json", plan)
    print(f"Run folder: {root}\nPress Ctrl+C once to pause after the current session.", flush=True)
    f1.setup_logging()
    stop = False
    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Saving the active session first.", flush=True)
    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, plan, refs, stopping=lambda:stop):
            print("Paused. Resume with --resume-latest.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
