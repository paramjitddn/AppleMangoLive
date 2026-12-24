"""Gate F3.8C. Sequential protected FILE_PAPER comparisons against verified F37-C."""
import argparse
import csv
from datetime import datetime
import gc
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import signal
from zipfile import ZipFile

from myQuant.tools import gate_f37c as previous, gate_f38c_rules as policy, gate_f38c_report as report
from myQuant.tools.gate_f38c_rules import BASE, A, B, C, CASES, build_case
from myQuant.tools.gate_f37c import batch, review, f1, signed

OUTPUT = previous.OUTPUT.parent / "GateF38C"
ARCHIVE = "GateF38C_analysis.zip"
REFERENCE = previous.OUTPUT / "20261220_203544_800932" / previous.ARCHIVE
REFERENCE_SHA = "a35f19ef15a508ba76a600d26920a31e09f4fb20c427d4d03b6ae724c78f1524"


def code_hash():
    digest = sha256(previous.code_hash().encode())
    for file in (policy.__file__, report.__file__, __file__):
        digest.update(Path(file).read_bytes())
    return digest.hexdigest()


def source_data(src, n, origin, f36):
    """A session may have been shared several times. Read the physical evidence once."""
    if origin == previous.prior.CASE:
        return json.loads(f36.read(src["record"]+".json"))
    if origin in previous.CASES:
        path = review.checkpoint(REFERENCE.parent,origin,n)
    elif origin in previous.prior.old.CASES:
        path = review.checkpoint(previous.prior.REFERENCE.parent,origin,n)
    else:
        path = Path(src["checkpoint"])
    return review.read(path)


def references():
    if batch.file_hash(REFERENCE) != REFERENCE_SHA:
        raise ValueError("F37-C archive changed")
    with ZipFile(REFERENCE) as z:
        old = json.loads(z.read("plan.json"))
        sessions = [s for s in csv.DictReader(StringIO(z.read("Analysis/sessions.csv").decode("utf-8-sig")))
                    if s["policy"] == previous.C]
    sources = old["sources"]
    active = f1.e1.plan()
    configs = {c:build_case(sources[0]["path"],c) for c in CASES}
    if (len(sources) != 180 or previous.code_hash() != old["code_sha256"]
            or old["parameters"] != previous.policy.PARAMS
            or any(active[k] != old[k] for k in ("rules","exit_csv_sha256"))
            or batch.calculate_config_hash(configs[BASE]) != old["cases"][previous.C]):
        raise ValueError("F37-C policy, settings or rules changed")
    refs, positions = {}, []
    with ZipFile(previous.REFERENCE) as f36:
        for n,(src,s) in enumerate(zip(sources,sessions,strict=True),1):
            rec,origin = src["record"],s["origin"]
            if (s["record"] != rec or int(s["recording"]) != n or batch.file_hash(src["path"]) != src["sha256"]):
                raise ValueError(f"Changed recording {rec}")
            data = source_data(src,n,origin,f36)
            signed(data,src,old,s["evidence_sha256"])
            rows = policy.audit(data,src,configs[BASE],BASE)
            refs[n] = (origin,data,rows)
            positions.extend(previous.prior.gate.report.positions(data,n,dict(recording=n)))
            if n % 30 == 0:
                print(f"Checked {n}/180 F37-C sessions",flush=True)
    groups = [r["group"] for _,_,rows in refs.values() for r in rows if r["group"]]
    if ((len(positions), *(sum(p[k] for p in positions) for k in
            ("material_loss","slow_tp2","fast_tp2","profitable_cts2"))) != (1006,31,244,180,93)
            or groups.count("parent") != 4 or groups.count("apple") != 7 or len(schedule(refs)) != 11):
        raise ValueError("F3.8B population changed. Refusing to expand the replay scope.")
    plan = dict(study="F3.8C", reference=str(REFERENCE), reference_sha256=REFERENCE_SHA,
                sources=sources, rules=old["rules"], exit_csv_sha256=old["exit_csv_sha256"],
                code_sha256=code_hash(), parameters=policy.PARAMS,
                cases={c:batch.calculate_config_hash(cfg) for c,cfg in configs.items()})
    return plan,refs


def difference(rows, source, target):
    # Include blocks as well as fills. A new APPLE opportunity following
    # a PARENT veto can invalidate a previously expected shared path.
    return next((r for r in rows if policy.action(source,r["group"]) != policy.action(target,r["group"])),None)


def schedule(refs):
    jobs = {}
    for n,(_,_,rows) in refs.items():
        paths = [BASE]
        for c in CASES[1:]:
            if all(difference(rows,other,c) for other in paths):
                paths.append(c)
        if len(paths)>1:
            jobs[n] = paths[1:]
    return jobs


def replay(cfg, src, hashes, books, case):
    data = batch.replay(cfg, src, hashes, books, 0,
                        before_session=policy.install, after_session=policy.collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = f1.e1.read_decisions(books/s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Workbook and decision ticks differ")
    s.update(side=src["side"], study_id=src["study_id"], policy=case, file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    return data


def verify(data, cfg, src, plan, books, case, baseline):
    s, = data["sessions"]
    book = books/s["workbook"]
    signed(data,src,plan,s["evidence_sha256"])
    if (s["policy"] != case or s["case_id"] != "FILE_PAPER"
            or s["config_hash"] != batch.calculate_config_hash(cfg) or s["special_reserve"] != 100000
            or book.parent != books or batch.file_hash(book) != s["workbook_sha256"]):
        raise ValueError(f"Changed or incomplete checkpoint {book}")
    rows = policy.audit(data,src,cfg,case)
    _, original, base_rows = baseline
    first, actual = difference(base_rows,BASE,case), difference(rows,BASE,case)
    if not first or not actual or any(first[k] != actual[k] for k in
            ("engine_tick","entry_rule","entry_price","group","zone")):
        raise ValueError(f"Unexpected first intervention for {src['record']}")
    tick = first["engine_tick"]

    def prefix(run):
        return [(e["entry_tick"],e["entry_price"],e["entry_rule"],e["quantity"])
                for e in run["entry_sizing"] if e["entry_tick"] < tick]
    if prefix(original) != prefix(data):
        raise ValueError("Divergence before first intervention")
    return rows


def run(root, plan, refs, *, stopping=lambda:False):
    results = {c:{} for c in CASES}
    total = sum(map(len,schedule(refs).values()))
    count = 0
    for n,src in enumerate(plan["sources"],1):
        paths = {BASE:refs[n]}
        results[BASE][n] = refs[n]
        for c in CASES[1:]:
            if stopping():
                return False
            record = review.checkpoint(root,c,n)
            # Check each actual path again, including new opportunities after a veto.
            shared = next((v for k,v in paths.items() if difference(v[2],k,c) is None), None)
            if shared:
                if record.exists():
                    raise ValueError(f"Unexpected redundant checkpoint {record}")
                results[c][n] = shared
                continue
            count += 1
            cfg = build_case(src["path"],c)
            books = record.parents[1]/"Workbooks"
            tag = f"[{count}/~{total}] {c} {src['record']} | {Path(src['path']).name}"
            if (batch.file_hash(src["path"]) != src["sha256"]
                    or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
                raise ValueError("Changed recording or exit rules")
            saved = record.is_file()
            if saved:
                data = review.read(record)
            else:
                print(f"Running {tag}",flush=True)
                books.mkdir(parents=True, exist_ok=True)
                data = replay(cfg,src,plan["rules"],books,c)
            rows = verify(data,cfg,src,plan,books,c,refs[n])
            if not saved:
                record.parent.mkdir(exist_ok=True)
                batch.save_json(record,data)
                gc.collect()
            print(f"{'Verified saved' if saved else 'Saved'} {tag} | "
                  f"{data['sessions'][0]['elapsed_seconds']:.1f}s",flush=True)
            results[c][n] = paths[c] = (c,data,rows)
    if stopping():
        return False
    if (review.read(root/"plan.json") != plan or plan["code_sha256"] != code_hash()
            or batch.file_hash(REFERENCE) != REFERENCE_SHA
            or any(batch.file_hash(src["path"]) != src["sha256"] for src in plan["sources"])):
        raise ValueError("Study files or inputs changed during the batch")
    print(f"Packaging {4*len(refs)} policy sessions from {count} checkpoints and shared evidence.",flush=True)
    report.package(root,results,plan,ARCHIVE)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=OUTPUT)
    parser.add_argument("--check",action="store_true",help="Check inputs and estimate work without replay")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume",type=Path)
    group.add_argument("--resume-latest",action="store_true")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output,ARCHIVE)
        if root is None:
            print("No unfinished Gate F3.8C run. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}",flush=True)
        if (root/ARCHIVE).is_file():
            print("This run is complete.")
            return
    print("Gate F3.8C | sequential FILE_PAPER | checking protected F37-C baseline...",flush=True)
    plan,refs = references()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Plan, strategy, inputs or settings changed. Refusing to mix runs.")
    jobs = schedule(refs)
    tasks = [(n,c) for n,cases in jobs.items() for c in cases]
    minutes = sum(refs[n][1]["sessions"][0]["elapsed_seconds"] for n,c in tasks)/60
    print("4 Zone B PARENT signals | 7 Zone C APPLE signals | 1,006 F37-C trades")
    print(f"{len(jobs)}/{len(refs)} recordings need replay | estimated {len(tasks)} sessions "
          f"({minutes:.0f} min at archived speed before saved work).")
    print("Estimated fresh sessions:", {c:sum(k==c for _,k in tasks) for c in CASES})
    print("Affected recordings:", ", ".join(plan["sources"][n-1]["record"] for n in jobs))
    if args.check:
        print("Read-only check complete. No sessions started.")
        return
    if root is None:
        root = output/datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root/"plan.json",plan)
    print(f"Run folder: {root}\nPress Ctrl+C once to pause after the current session.",flush=True)
    f1.setup_logging()
    stop = False

    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Saving the active session first.",flush=True)

    handler = signal.signal(signal.SIGINT,interrupt)
    try:
        if not run(root,plan,refs,stopping=lambda:stop):
            print("Paused. Resume with --resume-latest.")
    finally:
        signal.signal(signal.SIGINT,handler)


if __name__ == "__main__":
    main()
