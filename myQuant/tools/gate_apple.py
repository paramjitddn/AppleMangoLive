"""Compare four frozen APPLE policies, replaying every session that can diverge."""
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import csv
from datetime import datetime
import gc
from hashlib import sha256
import logging
from math import fsum
from pathlib import Path
from zipfile import BadZipFile

from myQuant.config.defaults import GATE_APPLE
from myQuant.tools import gate_b32 as batch, gate_c13 as sizing, gate_c21 as review
from myQuant.tools import gate_apple_archive as archive, gate_apple_rules as rules, gate_b35b
from myQuant.tools.gate_apple_rules import APPLE, CASES, build_case

ANALYSIS_ZIP = "GateApple_analysis.zip"
SOURCES = Path(__file__).with_name("gate_apple_sources.csv")
RULES = dict(archive.CURRENT_RULES)


def install(trader):
    """Decorate one offline engine only. No class or global strategy is changed."""
    cfg = trader.config
    spec = cfg["gate_c13"]
    if (cfg["run_profile"] != "FILE_PAPER" or cfg["execution"]["kind"] != "PAPER"
            or cfg["data_source"]["kind"] != "FILE" or cfg["capital"]["kind"] != "DUMMY"
            or spec["apple_study"] != "APPLE_AB_v1" or "gate_c21" in cfg):
        raise ValueError("APPLE is restricted to independent dummy FILE_PAPER sessions")
    strategy = trader.strategy
    engine = strategy.entry_permission_engine
    original = engine.evaluate_entry
    trader.apple_rows = []
    trader.apple_error = None

    def evaluate(*args, **kwargs):
        decision = original(*args, **kwargs)
        meta = decision.telemetry
        if not decision.allowed or meta.get("matched_entry_rule_id") != spec["apple_target"]:
            return decision
        try:
            window = strategy._preentry_market_window
            tick = trader.position_manager.paper_tick_number
            if window.last != engine.last_context.timestamp or tick != trader.source.file_simulator.index:
                raise ValueError("APPLE history does not end at the current decision")
            result = rules.measure(window, strategy.tick_count, meta, spec)
            veto = result["veto"]
            trader.apple_rows.append(dict(
                entry_decision_id=meta["entry_decision_id"], engine_tick=tick,
                decision_time=window.last.isoformat(), decision_price=window.quotes[-1][1],
                entry_rule=spec["apple_target"], original_lots=decision.lots, **result))
            if not veto:
                return decision
            return engine._decision(
                allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                reason="AVOID_RULE_BLOCK:" + veto, size_scalar=0.0,
                telemetry=dict(meta, permission_source="AVOID_RULE", final_action="BLOCK",
                               final_scalar=0., avoid_action="BLOCK", avoid_rule_ids=[veto],
                               avoid_reasons=[veto]))
        except Exception as exc:
            # A strategy-level exception handler must never turn an unmeasured
            # decision into a checkpoint that can be mistaken for a complete run.
            trader.apple_error = exc
            raise

    engine.evaluate_entry = evaluate


def collect(trader, data):
    if trader.apple_error is not None:
        raise RuntimeError("Incomplete APPLE measurements") from trader.apple_error
    rows = data["apple_decisions"] = trader.apple_rows
    executed = {e["entry_decision_id"]: e for e in data["entry_sizing"]}
    seen = set()
    for row in rows:
        key = row["entry_decision_id"]
        entry = executed.get(key)
        if not key or key in seen or (entry and (row["veto"] or entry["entry_rule"] != APPLE
                                                or entry["entry_tick"] != row["engine_tick"])):
            raise ValueError(f"Ambiguous APPLE execution at {row['engine_tick']}")
        seen.add(key)
        row.update(executed=bool(entry), position_id=entry["position_id"] if entry else None)
    if any(key not in seen for key, e in executed.items() if e["entry_rule"] == APPLE):
        raise ValueError("Missing measurement for an executed APPLE entry")
    data["sessions"][0].update(
        apple_candidates=len(rows), veto_1d=sum(r["veto"] == "APPLE_1D" for r in rows),
        veto_2c=sum(r["veto"] == "APPLE_2C" for r in rows))


def replay(cfg, src, hashes, books):
    data = sizing.replay(cfg, src, hashes, books, 1., before_session=install, after_session=collect)
    review.verify(data, src, hashes, cfg, books)
    return data


def code_hash():
    digest = sha256(review.code_hash().encode())
    for path in (Path(__file__), Path(rules.__file__), Path(archive.__file__), Path(gate_b35b.__file__), SOURCES):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def plan():
    with SOURCES.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 176 or len({r["sha256"] for r in rows}) != 176:
        raise ValueError("Expected exactly 176 unique APPLE recordings")
    sources, configs = [], {}
    for n, row in enumerate(rows, 1):
        path = GATE_APPLE["recordings"] / row["relative_path"]
        side, study_id = row["side"], int(row["study_id"])
        cohort = "Astra" if n <= 149 else "Selected"
        if ((n <= 149 and study_id != n) or (n > 149 and study_id <= 1000)
                or side not in ("CE", "PE") or not path.is_file()
                or batch.file_hash(path) != row["sha256"]):
            raise ValueError(f"Missing or changed APPLE recording {study_id}: {path}")
        sources.append(dict(path=str(path), side=side, study_id=study_id, cohort=cohort,
                            sha256=row["sha256"]))
        if side not in configs:
            configs[side] = {}
            for case in CASES:
                cfg = build_case(path, side, case)
                if not review.EmpiricalEntryPermission(cfg).avoid_rule_set:
                    raise ValueError("AvoidRules must be enabled")
                configs[side][case] = batch.calculate_config_hash(cfg)
            snap = batch.capture_enabled_rules(cfg)
            if any(snap[key]["sha256"] != digest for key, digest in RULES.items()):
                raise ValueError("EntryRules or AvoidRules differ from the reviewed baseline")
    if (len({s["study_id"] for s in sources}) != 176
            or Counter(s["side"] for s in sources) != {"CE": 94, "PE": 82}
            or sha256("".join(sorted(s["sha256"] for s in sources[:149])).encode()).hexdigest()
            != sizing.ASTRA_DIGEST):
        raise ValueError("Unexpected APPLE source membership")
    return dict(study="APPLE_AB_v1", cases=list(CASES), parameters=GATE_APPLE["parameters"],
                runner="selective_v1", archive_plan=str(archive.PLAN), archive_sha256=archive.PLAN_SHA,
                switches={k: dict(apple_1d=a, apple_2c=b) for k, (a, b) in GATE_APPLE["cases"].items()},
                sources=sources, rules=RULES, code_sha256=code_hash(), first_config_per_side=configs)


def affected(data):
    return any(r["match_1d"] or r["match_2c"] for r in data["apple_decisions"])


def screen(src, refs, cfg, hashes):
    """Only verified, unaffected Astra sessions can bypass all four replays."""
    if src["cohort"] != "Astra":
        return None, "selected"
    try:
        data, book = archive.baseline(src, refs[src["sha256"]], cfg, hashes)
        rows = archive.screen(data, book, Path(src["path"]), cfg["gate_c13"])
    except (KeyError, ValueError, TypeError, IndexError, OSError, BadZipFile, OverflowError) as exc:
        print(f"N{src['study_id']} archive check failed ({exc}). Replay all four.", flush=True)
        return None, "fallback"
    data["apple_decisions"] = rows
    if affected(data):
        print(f"N{src['study_id']} APPLE match. Replay R0 and all variants.", flush=True)
        return None, "archive_match"
    data["sessions"][0].update(apple_candidates=len(rows), veto_1d=0, veto_2c=0)
    return data, "archive_clear"


def stamp(data, src, case, cfg, origin, reason):
    # Keep the actual workbook's case_id, policy and config_hash intact.
    # The comparison configuration is a separate, independently frozen identity.
    session, = data["sessions"]
    session.pop("evidence_sha256", None)
    session.update(variant=case, cohort=src["cohort"], study_id=src["study_id"],
                   origin=origin, selection=reason, workbook_policy=session["policy"],
                   comparison_config_hash=batch.calculate_config_hash(cfg))
    session["evidence_sha256"] = review.checksum(data)
    return data


def restored_baseline(root, n, src, hashes, refs, cfg):
    data = review.read(review.checkpoint(root, "R0", n))
    s, = data["sessions"]
    if s.pop("evidence_sha256") != review.checksum(data):
        raise ValueError(f"Saved evidence changed for R0 recording {n}")
    if (s["variant"] != "R0" or s["study_id"] != src["study_id"] or s["cohort"] != src["cohort"]
            or s["comparison_config_hash"] != batch.calculate_config_hash(cfg)):
        raise ValueError(f"R0 configuration changed for recording {n}")
    if s["origin"] == "archive":
        ref = refs.get(src["sha256"])
        if not ref or s["selection"] != "archive_clear" or affected(data):
            raise ValueError(f"Cannot verify archived R0 for recording {n}")
        original, _ = archive.baseline(src, ref, cfg, hashes)
        if any(s[k] != v for k, v in original["sessions"][0].items()):
            raise ValueError(f"Archived baseline changed for recording {n}")
    elif s["origin"] == "replay":
        review.verify(data, src, hashes, cfg, root/"R0"/"Workbooks")
    else:
        raise ValueError(f"Unknown R0 origin for recording {n}")
    return data


def run(root, manifest, check=False):
    logging.basicConfig(level=logging.INFO, handlers=[logging.NullHandler()])
    logging.getLogger().setLevel(logging.INFO)
    hashes = manifest["rules"]
    refs = archive.references(hashes)
    counts = Counter()
    total = len(manifest["sources"])
    for n, src in enumerate(manifest["sources"], 1):
        path = Path(src["path"])
        if batch.file_hash(path) != src["sha256"]:
            raise ValueError(f"Recording changed: {path}")
        if n == 1 or n % 20 == 0:
            print(f"Checking recording {n}/{total} | {counts['replay']} fresh, "
                  f"{counts['archive'] + counts['reuse_R0']} reused", flush=True)
        baseline = None
        for case in CASES:
            record = review.checkpoint(root, case, n) if root else None
            saved = record is not None and record.is_file()
            cfg = build_case(path, src["side"], case)
            if case == "R0":
                if saved:
                    data = restored_baseline(root, n, src, hashes, refs, cfg)
                    s, = data["sessions"]
                    reason, origin = s["selection"], s["origin"]
                else:
                    data, reason = screen(src, refs, cfg, hashes)
                    origin = "archive" if data else "replay"
            elif reason in ("archive_clear", "fresh_clear"):
                # A first divergence needs an R0 permission matching either
                # veto. Without one, all downstream decisions are identical.
                origin = "reuse_R0"
                data = deepcopy(baseline)
                if saved:
                    expected = stamp(data, src, case, cfg, origin, reason)
                    if review.read(record) != expected:
                        raise ValueError(f"Reused evidence changed: {record}")
            else:
                origin = "replay"
                data = review.restore(root, case, n, src, hashes, cfg) if saved else None
            if saved:
                counts["verified"] += 1
            elif data is None:
                if check:
                    counts["pending"] += 1
                    if case == "R0" and reason == "selected":
                        counts["unscreened"] += 1
                        break  # A fresh R0 decides which variants are needed.
                    continue
                print(f"[{n}/{total}] {case} {src['cohort']} N{src['study_id']} {path.name}", flush=True)
                books = root / case / "Workbooks"
                books.mkdir(parents=True, exist_ok=True)
                data = replay(cfg, src, hashes, books)
                s, = data["sessions"]
                print(f"  {s['accepted_entries']} trades | 1D vetoes {s['veto_1d']} | "
                      f"2C vetoes {s['veto_2c']} | {s['elapsed_seconds']:.1f}s", flush=True)
                gc.collect()
            if case == "R0":
                baseline = data
                if reason == "selected":
                    reason = "fresh_match" if affected(data) else "fresh_clear"
            counts[origin] += 1
            if not saved and not check:
                record.parent.mkdir(parents=True, exist_ok=True)
                batch.save_json(record, stamp(data, src, case, cfg, origin, reason))
    if check:
        print(f"Verified {counts['verified']}/{total*len(CASES)} completed sessions. "
              f"Remaining full replays: {counts['pending']} plus three per match among "
              f"{counts['unscreened']} unscreened recordings.")
        return
    if code_hash() != manifest["code_sha256"] or review.read(root/"plan.json") != manifest:
        raise ValueError("Runner, engine or saved plan changed while replaying")
    print(f"{counts['replay']} replays, {counts['archive']} archive baselines, "
          f"{counts['reuse_R0']} unchanged variants.", flush=True)
    batch.summarize(root, manifest, archive_name=ANALYSIS_ZIP, extra_tables=("apple_decisions",),
                    summary_rows=summaries, comparison_rows=comparisons)


def summaries(tables):
    result = review.summaries(tables)
    sessions = {s["recording"]: s for s in tables["sessions"]}
    # Report the requested switches alongside the actual workbook identity.
    for s in sessions.values():
        s.update(GATE_APPLE["parameters"])
        s["apple_1d"], s["apple_2c"] = GATE_APPLE["cases"][s["variant"]]
    positions = defaultdict(list)
    for row in result["position_points"]:
        positions[row["recording"]].append(row)
        row.update(study_id=sessions[row["recording"]]["study_id"],
                   material_loss=not row["tp1"] and round(row["gross_points"], 8) <= -1,
                   strong=round(row["net_points"], 8) >= 2)
    for d in tables["apple_decisions"]:
        # The next actual entry can use any rule. No matching cooldown and
        # no assumption that a later entry was caused by the veto.
        following = next((p for p in positions[d["recording"]]
                          if p["entry_tick"] > d["engine_tick"]), None) if d["veto"] else None
        d["study_id"] = sessions[d["recording"]]["study_id"]
        d["seconds_to_next"] = ((datetime.fromisoformat(following["entry_time"])
                                 - datetime.fromisoformat(d["decision_time"])).total_seconds()
                                if following else None)
        for key in ("entry_tick", "entry_rule", "entry_price", "gross_points", "net_points",
                    "final_reason", "slow_tp2"):
            d["next_" + key] = following[key] if following else None
    for row in result["by_recording"]:
        s = sessions[row["recording"]]
        row.update({k: s[k] for k in (
            "study_id", "apple_candidates", "veto_1d", "veto_2c", "origin", "selection",
            "workbook_policy", "config_hash", "comparison_config_hash")})
    return result


def impact(old, new):
    """Match actual positions, never credit a new winner for a lost one."""
    def index(rows):
        entries = {(r["recording"], r["entry_tick"]): r for r in rows}
        if len(entries) != len(rows):
            raise ValueError("Duplicate position key")
        return entries

    a, b = index(old), index(new)
    common = a.keys() & b.keys()
    result = dict(matched=len(common), added=len(b)-len(common), missing=len(a)-len(common))
    for field in ("slow_tp2", "strong"):
        kept = sum(a[k][field] and b[k][field] for k in common)
        result[field+"_retained"] = kept
        result[field+"_lost"] = sum(r[field] for r in old)-kept
        result[field+"_gained"] = sum(r[field] for r in new)-kept
    days = defaultdict(float)
    for sign, group in ((-1, old), (1, new)):
        for row in group:
            days[row["date"]] += sign * row["net_points"]
    result["delta_net_ex_best_day"] = fsum(days.values()) - max([0., *days.values()])
    for prefix, rows in (("ref_", old), ("case_", new)):
        totals = sizing._totals(rows)
        for k in ("positions", "tp1", "tp2", "slow_tp2", "gross_win_points", "gross_loss_points",
                  "gross_points", "fee_points", "net_points", "net_pnl", "losses"):
            result[prefix+k] = totals[k]
        losses = [r for r in rows if not r["tp1"] and round(r["gross_points"], 8) < 0]
        result[prefix+"pre_tp1_losses"] = len(losses)
        result[prefix+"pre_tp1_loss_points"] = -fsum(r["gross_points"] for r in losses)
        result[prefix+"material_losses"] = sum(r["material_loss"] for r in losses)
        result[prefix+"material_loss_points"] = -fsum(r["gross_points"] for r in losses if r["material_loss"])
    for key in ("gross_points", "net_points", "net_pnl"):
        result["delta_"+key] = result["case_"+key] - result["ref_"+key]
    for key in ("material", "pre_tp1"):
        result[key+"_points_saved"] = result["ref_"+key+"_loss_points"] - result["case_"+key+"_loss_points"]
    return result


def comparisons(cases):
    result = dict(summary=[r for case in cases for r in case["bot_summary"]],
                  sessions=[r for case in cases for r in case["by_recording"]],
                  comparison=[], trade_changes=[])
    groups = sorted({(r["cohort"], r["side"]) for r in cases[0]["by_recording"]})
    for i, j in ((0, 1), (0, 2), (0, 3), (1, 3), (2, 3)):
        for cohort, side in groups:
            _, rows = review.compare_pair(cases[i], cases[j], cohort, side)
            result["trade_changes"].extend(rows)
        for cohort, side in [("All", "All"), *groups, *((c, "All") for c in sorted({g[0] for g in groups}))]:
            for scope in ("All", "APPLE"):
                old, new = [[r for r in cases[k]["position_points"]
                             if (cohort == "All" or r["cohort"] == cohort)
                             and (side == "All" or r["side"] == side)
                             and (scope == "All" or r["entry_rule"] == APPLE)] for k in (i, j)]
                result["comparison"].append(dict(
                    reference=CASES[i], policy=CASES[j], cohort=cohort, side=side, scope=scope,
                    **impact(old, new)))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=GATE_APPLE["output"])
    parser.add_argument("--check", action="store_true", help="Verify without starting replays")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", type=Path, help="Exact dated run folder")
    group.add_argument("--resume-latest", action="store_true", help="Newest incomplete APPLE batch")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ANALYSIS_ZIP)
        if root is None:
            print(f"No unfinished APPLE batch in {output}. No new run started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root / ANALYSIS_ZIP).exists():
            print("Batch already complete.")
            return
    manifest = plan()
    if root and review.read(root / "plan.json") != manifest:
        raise ValueError("Code, inputs, settings or rules changed. Refusing to mix results.")
    total = len(manifest["sources"])*len(CASES)
    print(f"APPLE | {len(manifest['sources'])} recordings | {total} policy results, selective FILE_PAPER replay | "
          "R0 original, R1 1D, R2 2C, R3 both")
    if args.check:
        run(root, manifest, check=True)
        print("Preflight passed. No replays started.")
        return
    if root is None:
        root = output / datetime.now().strftime(batch.RUN_TIMESTAMP)
        root.mkdir(parents=True)
        batch.save_json(root / "plan.json", manifest)
    print(f"Run folder: {root}", flush=True)
    try:
        run(root, manifest)
    except KeyboardInterrupt:
        print("Interrupted. Wait for the process to exit, then use --resume-latest.")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
