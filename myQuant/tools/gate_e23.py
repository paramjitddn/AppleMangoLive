"""Gate E2.3. Four protected APPLE policies on the 176 Gate E1 recordings.

Use python -B -m myQuant.tools.gate_e23 to start, Ctrl+C once to pause and
--resume-latest to continue. --check verifies evidence without trading or writing.
"""
import argparse
from collections import Counter
from datetime import datetime
import gc
from hashlib import sha256
import logging
from math import fsum
from pathlib import Path
import signal

from myQuant.tools import gate_b35b, gate_e1 as e1, gate_e23_rules as rules
from myQuant.tools.gate_e1 import APPLE, batch, review
from myQuant.tools.gate_e23_rules import CASES, REFERENCE, build_case

OUTPUT = e1.OUTPUT.parent / "GateE23"
ARCHIVE = "GateE23_analysis.zip"
BASE = e1.OUTPUT / "20261217_190152_533793"
PROTECTED = "E1_PROTECTION"
PLAN_SHA = "009dce6b7fd58b2df1d8484fccf64a50df0f9cb6ee14df3efd5d0c9d3e3842a0"


def plan():
    reference = e1.plan()
    if (batch.file_hash(BASE / "plan.json") != PLAN_SHA or review.read(BASE / "plan.json") != reference):
        raise ValueError("The 176 sources, engine, rules or settings differ from the reviewed E1 run")
    digest = sha256(reference["code_sha256"].encode())
    for path in (__file__, rules.__file__, rules.archive.__file__, gate_b35b.__file__):
        digest.update(Path(path).read_bytes())
    sources = reference["sources"]
    for n, source in enumerate(sources, 1):
        source["reference_sha256"] = batch.file_hash(review.checkpoint(BASE, PROTECTED, n))
    return dict(study="E2.3", reference=str(BASE), reference_plan_sha256=PLAN_SHA,
                cases={c: dict(build_case(sources[0]["path"], c)["gate_e23"]) for c in CASES},
                rules=reference["rules"], exit_csv_sha256=reference["exit_csv_sha256"],
                code_sha256=digest.hexdigest(), sources=sources)


def reference_data(n, src, cfg):
    record = review.checkpoint(BASE, PROTECTED, n)
    if batch.file_hash(record) != src["reference_sha256"]:
        raise ValueError(f"E1 checkpoint changed: {record}")
    data = review.read(record)
    books = record.parents[1] / "Workbooks"
    e1.verify(data, e1.build_case(src["path"], PROTECTED), src, books)
    s, = data["sessions"]
    if (not s["entry_diagnostics_complete"] or s["side"] != src["side"]
            or s["accepted_entries"] != len(data["entry_sizing"])):
        raise ValueError(f"Incomplete protected E1 evidence for {n}")
    batch.verify_trades(data["entry_sizing"], data["tp1_ratchet"], data["exit_legs"], 0)
    data["apple_decisions"] = rules.screen(data, src, books / s["workbook"], cfg["gate_e23"])
    return data


def collect(trader, data):
    if trader.e23_error:
        raise RuntimeError("Incomplete E2.3 decision history") from trader.e23_error
    data["apple_decisions"] = trader.e23_rows


def replay(cfg, src, hashes, books):
    data = batch.replay(cfg, src, hashes, books, 0, before_session=rules.install, after_session=collect)
    s, = data["sessions"]
    data["decisions"] = e1.read_decisions(books / s["workbook"], data["entry_sizing"])
    reasons = Counter(r["reason"] for r in data["decisions"])
    s.update(side=src["side"], study_id=src["study_id"], file_apple_protection=True,
             veto_1d=reasons["AVOID_RULE_BLOCK:APPLE_1D"], veto_2c=reasons["AVOID_RULE_BLOCK:APPLE_2C"])
    return data


def first_match(reference, spec):
    # A variant cannot diverge before its first veto. Always run the entire
    # session from tick one when a match exists, including all later retries.
    return next((row for row in reference["apple_decisions"] if rules.veto(row, spec)), None)


def finish(data, cfg, origin, first=None):
    """Reconcile research observations with actual permission and execution records."""
    rows = data["apple_decisions"]
    events = {d["entry_decision_id"]: d for d in data["decisions"] if d["entry_rule"] == APPLE
              and (d["allowed"] or d["reason"] in (rules.BLOCK+rules.VETO_A, rules.BLOCK+rules.VETO_B))}
    if len(events) != len(rows):
        raise ValueError("Incomplete APPLE permission audit")
    actual = next((r for r in rows if r["veto"]), None)
    if ((actual is None) != (first is None) or first is not None and
            (actual["engine_tick"], actual["veto"]) != (first["engine_tick"], rules.veto(first, cfg["gate_e23"]))):
        raise ValueError("First veto does not reproduce the protected E1 decision")
    for row in rows:
        d = events.pop(row["entry_decision_id"])
        if (d["engine_tick"] != row["engine_tick"] or d["allowed"] == bool(row["veto"])
                or row["veto"] != rules.veto(row, cfg["gate_e23"])
                or row["veto"] and (d["executed"] or d["reason"] != rules.BLOCK + row["veto"])):
            raise ValueError("E2.3 decision does not match the engine log")
        row.update(executed=d["executed"], timestamp=d["timestamp"])
    s, = data["sessions"]
    s.pop("evidence_sha256", None)
    # Preserve actual workbook case_id/config_hash even when no replay was necessary.
    s.update(policy=cfg["gate_b32_case"], origin=origin,
             comparison_config_hash=batch.calculate_config_hash(cfg),
             veto_a=sum(r["veto"] == rules.VETO_A for r in rows),
             veto_b=sum(r["veto"] == rules.VETO_B for r in rows))
    s["evidence_sha256"] = review.checksum(data)
    return data


def verify(data, cfg, src, root, origin):
    case = cfg["gate_b32_case"]
    s, = data["sessions"]
    if (s["policy"] != case or s["origin"] != origin or s["study_id"] != src["study_id"]
            or s["comparison_config_hash"] != batch.calculate_config_hash(cfg)):
        raise ValueError(f"Wrong E2.3 checkpoint for {case}, {src['path']}")
    folder = root / case if origin == "replay" else BASE / PROTECTED
    actual = cfg if origin == "replay" else e1.build_case(src["path"], PROTECTED)
    e1.verify(data, actual, src, folder / "Workbooks")


def summaries(tables):
    stats = e1.summaries(tables)
    positions = stats["position_points"]
    observed = {(r["recording"], r["entry_decision_id"]): r for r in tables["apple_decisions"]}
    by_recording = {}
    for p in positions:
        by_recording.setdefault(p["recording"], []).append(p)
        row = observed.get((p["recording"], p["entry_decision_id"]), {})
        if (p["entry_rule"] == APPLE) != bool(row.get("executed")):
            raise ValueError("Unmatched APPLE position")
        for k in ("apple_ordinal", "favorable", "high_quality", "match_a", "match_b"):
            p[k] = row.get(k)
    for d in tables["apple_decisions"]:
        later = next((p for p in by_recording.get(d["recording"], ())
                      if p["entry_tick"] > d["engine_tick"]), None) if d["veto"] else None
        d["seconds_to_next"] = ((datetime.fromisoformat(later["entry_time"]) -
                                 datetime.fromisoformat(d["timestamp"])).total_seconds() if later else None)
        for k in ("entry_tick", "entry_rule", "entry_price", "net_points", "final_reason", "slow_tp2"):
            d["next_"+k] = later[k] if later else None
    return stats


def totals(rows):
    n = len(rows)
    losses = sum(r["net_pnl"] < 0 for r in rows)
    return dict(positions=n, losses=losses, loss_pct=100*losses/n if n else None,
                material_losses=sum(r["material_loss"] for r in rows),
                material_loss_points=-fsum(r["gross_points"] for r in rows if r["material_loss"]),
                gross_wins=fsum(max(0, r["gross_points"]) for r in rows),
                gross_losses=fsum(min(0, r["gross_points"]) for r in rows),
                **{k: fsum(r[k] for r in rows) for k in ("gross_points", "fee_points", "net_points", "net_pnl")},
                **{k: sum(r[k] for r in rows) for k in ("tp1", "tp2", "strong", "slow_tp2")})


def comparison(cases):
    summary, changes, pairs, trades = [], [], [], []
    for case, result in zip(CASES, cases, strict=True):
        for a, b in zip(cases[0]["by_recording"], result["by_recording"], strict=True):
            if (a["source_sha256"], a["ticks"], a["recording"]) != (b["source_sha256"], b["ticks"], b["recording"]):
                raise ValueError("Unequal E2.3 recording or replay length")
            pairs.append(dict(policy=case, recording=b["recording"], source_file=b["source_file"],
                              side=b["side"], origin=b["origin"], veto_a=b["veto_a"], veto_b=b["veto_b"],
                              ref_entries=a["accepted_entries"], entries=b["accepted_entries"],
                              delta_net_pnl=b["net_pnl"]-a["net_pnl"]))
        for side in ("ALL", "CE", "PE"):
            for scope in ("ALL", "APPLE", "favorable", "high_quality"):
                rows = [p for p in result["position_points"] if (side == "ALL" or p["side"] == side)
                        and (scope == "ALL" or (p["entry_rule"] == APPLE and (scope == "APPLE" or p[scope])))]
                summary.append(dict(policy=case, side=side, scope=scope, **totals(rows)))
        if case == REFERENCE:
            continue
        old, new = cases[0]["position_points"], result["position_points"]
        def indexed(rows):
            idx = {(p["recording"], p["entry_tick"]): p for p in rows}
            if len(rows) != len(idx):
                raise ValueError("Ambiguous position tick")
            return idx
        before, after = indexed(old), indexed(new)
        for key in sorted(before.keys() | after.keys()):
            a, b = before.get(key, {}), after.get(key, {})
            status = "added" if not a else "missing" if not b else "retained"
            if a and b and a["quantity"] != b["quantity"]:
                status = "resized"
            if a and b and (a["final_time"], a["final_reason"], a["gross_points"]) != (
                    b["final_time"], b["final_reason"], b["gross_points"]):
                status = "changed_exit"
            row = dict(policy=case, recording=key[0], entry_tick=key[1], status=status,
                       side=(a or b)["side"], source_file=(a or b)["source_file"])
            for prefix, p in (("ref_", a), ("case_", b)):
                for field in ("entry_rule", "entry_time", "entry_price", "quantity", "net_points", "net_pnl",
                              "material_loss", "strong", "slow_tp2", "high_quality", "match_a", "match_b"):
                    row[prefix+field] = p.get(field)
            trades.append(row)
        for side in ("ALL", "CE", "PE"):
            for scope in ("ALL", "APPLE"):
                def choose(index):
                    return {k: p for k, p in index.items() if (side == "ALL" or p["side"] == side)
                            and (scope == "ALL" or p["entry_rule"] == APPLE)}
                a, b = choose(before), choose(after)
                x, y = totals(list(a.values())), totals(list(b.values()))
                diff = dict(reference=REFERENCE, policy=case, side=side, scope=scope,
                            missing=len(a.keys()-b.keys()), added=len(b.keys()-a.keys()),
                            losses_saved=x["losses"]-y["losses"],
                            material_losses_saved=x["material_losses"]-y["material_losses"],
                            material_points_saved=x["material_loss_points"]-y["material_loss_points"],
                            net_losing_points_avoided=-fsum(min(0, a[k]["net_points"]) for k in a.keys()-b.keys()),
                            net_winning_points_sacrificed=fsum(max(0, a[k]["net_points"]) for k in a.keys()-b.keys()),
                            added_net_points=fsum(b[k]["net_points"] for k in b.keys()-a.keys()),
                            delta_net_points=y["net_points"]-x["net_points"], delta_net_pnl=y["net_pnl"]-x["net_pnl"])
                for metric in ("strong", "slow_tp2", "high_quality"):
                    ref, test = [{k for k, p in group.items() if p[metric]} for group in (a, b)]
                    diff.update({metric+"_retained": len(ref & test), metric+"_lost": len(ref-test),
                                 metric+"_gained": len(test-ref)})
                changes.append(diff)
    return dict(summary=summary, comparison=changes, paired_sessions=pairs, trade_changes=trades)


def run(root, manifest, *, check=False, stopping=lambda: False):
    total = len(manifest["sources"])*len(CASES)
    done = remaining = fresh = 0
    counts = Counter()
    for n, src in enumerate(manifest["sources"], 1):
        path = Path(src["path"])
        if stopping():
            return False
        if batch.file_hash(path) != src["sha256"]:
            raise ValueError(f"Source changed during study: {path}")
        if n == 1 or n % 20 == 0:
            print(f"Recording {n}/{total//4} | {done}/{total} verified", flush=True)
        for case in CASES:
            if stopping():
                return False
            record = review.checkpoint(root, case, n) if root else None
            cfg = build_case(path, case)
            first = None if case == REFERENCE else first_match(base, cfg["gate_e23"])
            origin = "E1_PROTECTION" if case == REFERENCE else "replay" if first else "identical"
            saved = record is not None and record.is_file()
            if saved:
                data = review.read(record)
            elif case == REFERENCE:
                data = finish(reference_data(n, src, cfg), cfg, origin)
            elif first:
                remaining += 1
                if check:
                    continue
                print(f"[{done+1}/{total}] {case} {path.name} | first veto tick {first['engine_tick']}", flush=True)
                if batch.file_hash(e1.rules_path(cfg)) != manifest["exit_csv_sha256"]:
                    raise ValueError("Exit rules changed during replay")
                books = root / case / "Workbooks"
                books.mkdir(parents=True, exist_ok=True)
                data = finish(replay(cfg, src, manifest["rules"], books), cfg, origin, first)
                s, = data["sessions"]
                if (s["ticks"], s["last_tick"]) != (base["sessions"][0]["ticks"], base["sessions"][0]["last_tick"]):
                    raise ValueError(f"Replay length differs from E1 for {path}")
                print(f"  {s['accepted_entries']} positions | A {s['veto_a']}, B {s['veto_b']} | "
                      f"{s['elapsed_seconds']:.1f}s", flush=True)
                gc.collect()
            elif check:
                continue
            else:
                # These variants never change an accepted E1 permission. Keep
                # workbook provenance and independently sign the policy result.
                data = dict(base, sessions=[dict(base["sessions"][0])])
                data = finish(data, cfg, origin)
            verify(data, cfg, src, root, origin)
            if case == REFERENCE:
                base = data
                for row in base["apple_decisions"]:
                    counts["apple"] += 1
                    for k in ("match_a", "match_b", "favorable", "high_quality"):
                        counts[k] += int(row[k])
            if not saved and not check:
                record.parent.mkdir(parents=True, exist_ok=True)
                batch.save_json(record, data)
            done += int(saved or not check)
            fresh += int(origin == "replay")
    print(f"Protected APPLE {counts['apple']} | favorable {counts['favorable']} | "
          f"high quality {counts['high_quality']} | A {counts['match_a']}, B {counts['match_b']}")
    if check:
        print(f"Verified {done}/{total} saved results. Full replays remaining: {remaining}.")
        return True
    if stopping():
        return False
    if done != total or plan() != manifest or review.read(root / "plan.json") != manifest:
        raise ValueError("Incomplete results or changed inputs, rules, code or settings")
    print(f"{done} policy results | {fresh} full replays | {done-fresh} verified reference or identical", flush=True)
    batch.summarize(root, manifest, archive_name=ARCHIVE, extra_tables=("decisions", "apple_decisions"),
                    summary_rows=summaries, comparison_rows=comparison)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true", help="Verify only, no new files or replays")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume-latest", action="store_true")
    group.add_argument("--resume", type=Path, help="Exact dated run folder")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print(f"No unfinished E2.3 run in {output}. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root / ARCHIVE).is_file():
            print("E2.3 already complete.")
            return
    manifest = plan()
    count = len(manifest["sources"])
    print(f"Gate E2.3 | {count} recordings | {count*len(CASES)} results | protected E1, A, B, combined")
    print("FILE_PAPER | INR 300,000 | trade 10%, daily 5% | unchanged E1 sizing and exits", flush=True)
    if root and review.read(root / "plan.json") != manifest:
        raise ValueError("Code, settings, sources, rules or reference changed. Refusing to mix results.")
    if args.check:
        run(root, manifest, check=True)
        print("Preflight passed. No replays started.")
        return
    if root is None:
        root = output / datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root / "plan.json", manifest)
    print(f"Run folder: {root}", flush=True)
    logging.basicConfig(level=logging.INFO, handlers=[logging.NullHandler()])
    logging.getLogger().setLevel(logging.INFO)
    stop = False

    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Stopping after this session is saved. Please wait.", flush=True)

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, manifest, stopping=lambda: stop):
            print("Paused. Use --resume-latest to continue.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
