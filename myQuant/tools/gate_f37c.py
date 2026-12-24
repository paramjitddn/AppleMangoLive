"""Gate F3.7C. Sequential, protected FILE_PAPER sizing comparison against F3.6C."""
import argparse
from datetime import datetime
import gc
from hashlib import sha256
import json
from pathlib import Path
import signal
from zipfile import ZipFile

from myQuant.tools import gate_f37c_rules as policy, gate_f37c_report as report
from myQuant.tools.gate_f37c_rules import BASE, A, B, C, CASES, prior, build_case
from myQuant.tools.gate_f36c import batch, review, f1

OUTPUT = prior.OUTPUT.parent / "GateF37C"
ARCHIVE = "GateF37C_analysis.zip"
REFERENCE = prior.OUTPUT / "20261220_193421_895444" / "GateF36C_analysis.zip"
REFERENCE_SHA = "4cca6c8bba92fa2e6adc9083a9e6697387f684b1bc7389312e25e4e3637f3c4e"


def code_hash():
    digest = sha256(prior.old.code_hash().encode())
    for module in (prior, policy.recovery, policy, report):
        digest.update(Path(module.__file__).read_bytes())
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


def signed(data, src, plan, digest):
    s, = data["sessions"]
    unsigned = dict(data, sessions=[{k:v for k,v in s.items() if k != "evidence_sha256"}])
    if (s["evidence_sha256"] != digest or review.checksum(unsigned) != digest
            or (s["source_sha256"], s["ticks"], s["last_tick"]) !=
               (src["sha256"], src["ticks"], src["last_tick"])
            or any(s[k+"_rules_sha256"] != v for k,v in plan["rules"].items())
            or (s["zone_sizing"], s["zone_c_fraction"], s["sizing_distance_points"]) != (True,.5,13)):
        raise ValueError(f"Changed session evidence for {src['record']}")


def references():
    """F36C replaced five complete F35-C paths. Select the physical origin of every other path."""
    if batch.file_hash(REFERENCE) != REFERENCE_SHA or batch.file_hash(prior.REFERENCE) != prior.ARCHIVE_SHA:
        raise ValueError("F36C or F35-C archive changed")
    with ZipFile(prior.REFERENCE) as z:
        old = json.loads(z.read("plan.json"))
        sessions = prior.read_rows(z, "sessions")
    sources = old["sources"]
    path = sources[0]["path"]
    current = f1.e1.plan()
    if (len(sources) != 180 or prior.old.code_hash() != old["code_sha256"]
            or any(old[k] != current[k] for k in ("rules","exit_csv_sha256"))
            or batch.calculate_config_hash(prior.old.build_case(path,prior.old.C)) != old["cases"][prior.old.C]):
        raise ValueError("The frozen F35-C strategy, rules or sources changed")
    configs = {c:build_case(path,c) for c in CASES}
    refs = {}
    with ZipFile(REFERENCE) as z:
        info = json.loads(z.read("plan.json"))
        if (info["archive_sha256"] != prior.ARCHIVE_SHA or info["runner_sha256"] != batch.file_hash(prior.__file__)
                or info["parameters"] != prior.PARAMS or info["case"] != prior.CASE):
            raise ValueError("F36C lineage changed")
        replacements = set(info["targets"]) | set(info["control"])
        for n,(src,s) in enumerate(zip(sources,sessions,strict=True),1):
            rec, origin = src["record"], s["origin"]
            if (s["record"] != rec or int(s["recording"]) != n
                    or batch.file_hash(src["path"]) != src["sha256"]):
                raise ValueError(f"Changed source {rec}")
            if rec in replacements:
                data = json.loads(z.read(rec+".json"))
                saved, = data["sessions"]
                origin = prior.CASE
                digest = saved["evidence_sha256"]
                if (saved["policy"] != origin or
                        saved["config_hash"] != batch.calculate_config_hash(prior.build_case(src["path"]))):
                    raise ValueError(f"Unexpected F36C session {rec}")
            else:
                record = (review.checkpoint(prior.REFERENCE.parent,origin,n)
                          if origin in prior.old.CASES else Path(src["checkpoint"]))
                data, digest = review.read(record), s["evidence_sha256"]
            signed(data,src,old,digest)
            rows = policy.audit(data,src,configs[BASE],BASE)
            refs[n] = (origin,data,rows)
            if n % 30 == 0:
                print(f"Checked {n}/180 baseline sessions",flush=True)
    targets = [r for _,_,rows in refs.values() for r in rows if r["eligible"]]
    if (sum(len(d["entry_sizing"]) for _,d,_ in refs.values()),
        sum(any(r["eligible"] for r in rows) for _,_,rows in refs.values()), len(targets),
        sum(r["cohort"]=="persistent" for r in targets),sum(r["weak"] for r in targets)) != (1006,40,52,17,5):
        raise ValueError("Reviewed F3.7B recovery population did not reproduce")
    selected = []
    for n,(_,data,rows) in refs.items():
        keys = {r["entry_decision_id"] for r in rows if r["eligible"]}
        if keys:
            positions = prior.gate.report.positions(data,n,dict(recording=n))
            selected.extend(e for e in positions if e["entry_decision_id"] in keys)
    if (len(selected), *(sum(e[k] for e in selected) for k in
                        ("slow_tp2","fast_tp2","profitable_cts2"))) != (52,15,7,7):
        raise ValueError("Baseline winners changed")
    plan = dict(study="F3.7C", reference=str(REFERENCE), reference_sha256=REFERENCE_SHA,
                inherited_sha256=prior.ARCHIVE_SHA, sources=sources, rules=old["rules"],
                exit_csv_sha256=old["exit_csv_sha256"], code_sha256=code_hash(),
                parameters=policy.PARAMS, cases={c:batch.calculate_config_hash(cfg) for c,cfg in configs.items()})
    return plan,refs


def difference(rows, source, target):
    """The first different whole-lot allocation determines whether replay is necessary."""
    return next((r for r in rows if r["eligible"] and r["sizes"][source] != r["sizes"][target]), None)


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
    if not first or not actual or first["engine_tick"] != actual["engine_tick"]:
        raise ValueError(f"First sizing change differs for {src['record']}")
    tick = first["engine_tick"]

    def prefix(run):
        return [(e["entry_tick"],e["entry_price"],e["entry_rule"],e["quantity"])
                for e in run["entry_sizing"] if e["entry_tick"] < tick]
    if (prefix(original) != prefix(data) or actual["lots"] != first["sizes"][case]
            or actual["entry_price"] != first["entry_price"]):
        raise ValueError("Divergence before first sizing change")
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
            # Check the complete observed path again. Earlier added lots can
            # change later daily headroom and invalidate a projected match.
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
            or batch.file_hash(REFERENCE) != REFERENCE_SHA or batch.file_hash(prior.REFERENCE) != prior.ARCHIVE_SHA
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
            print("No unfinished Gate F3.7C run. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}",flush=True)
        if (root/ARCHIVE).is_file():
            print("This run is complete.")
            return
    print("Gate F3.7C | sequential FILE_PAPER | checking protected F36C baseline...",flush=True)
    plan,refs = references()
    if root and review.read(root/"plan.json") != plan:
        raise ValueError("Plan, strategy, inputs or settings changed. Refusing to mix runs.")
    jobs = schedule(refs)
    tasks = [(n,c) for n,cases in jobs.items() for c in cases]
    minutes = sum(refs[n][1]["sessions"][0]["elapsed_seconds"] for n,c in tasks)/60
    print("52 productive APPLE recoveries | 17 persistent | 35 higher efficiency | 5 restricted in C")
    print(f"{len(jobs)}/{len(refs)} recordings need replay | estimated {len(tasks)} sessions "
          f"({minutes:.0f} min at archived speed before saved work).")
    print("Estimated fresh sessions:", {c:sum(k==c for _,k in tasks) for c in CASES})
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

    previous = signal.signal(signal.SIGINT,interrupt)
    try:
        if not run(root,plan,refs,stopping=lambda:stop):
            print("Paused. Resume with --resume-latest.")
    finally:
        signal.signal(signal.SIGINT,previous)


if __name__ == "__main__":
    main()
