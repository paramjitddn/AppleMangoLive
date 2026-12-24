"""Gate C2.1. Five AvoidRules variants with a fixed one-point sizing reserve.

From AppleMango use python -B -m myQuant.tools.gate_c21 --check, then omit
--check. Use --resume-latest after the previous process has stopped.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import gc
from hashlib import sha256
import json
import logging
from math import fsum, isclose
from pathlib import Path

from myQuant.config.defaults import GATE_C21 as SETTINGS
from myQuant.core.empirical_entry_permission import CsvAvoidRuleSet as Rules, EmpiricalEntryPermission
from myQuant.tools import gate_c13 as reference
from myQuant.tools import gate_b32 as batch

ANALYSIS_ZIP = "GateC21_analysis.zip"
CASES = SETTINGS["cases"]
ASTRA, DEC14 = "Astra", "Dec14"
RESERVE = SETTINGS["reserve_points"]


def effective(case, side):
    return "R3" if case == "R4" and side == "PE" else case


def build_case(path, case, cohort=ASTRA):
    if case not in CASES or cohort not in (ASTRA, DEC14) or RESERVE != 1.0:
        raise ValueError("Invalid Gate C2.1 case, cohort or reserve")
    side = reference.option_side(path)
    policy = effective(case, side)
    if policy == "R0" and cohort == ASTRA:
        return reference.build_case(path, 10, RESERVE)
    settings = SETTINGS if cohort == ASTRA else dict(SETTINGS, dummy_capital=SETTINGS["oos_capital"])
    sizing = dict(side=side, policy=policy, reserve_points=RESERVE,
                  fast_tp2_seconds=settings["fast_tp2_seconds"])
    return batch.build_case(path, 10, 0, settings=settings, sizing_study=sizing,
                            avoid_study=policy if policy != "R0" else None)


def collect(trader, data):
    """Run after settlement. Compare vetoes on the variant's actual decision inputs."""
    engine = trader.strategy.entry_permission_engine
    entries = {e["entry_decision_id"]: e for e in data["entry_sizing"]}
    if engine.c21_history is not None:
        closed = [(pid, loss) for pid, _, loss in engine.c21_history]
        if [pid for pid, _ in closed] != [e["position_id"] for e in entries.values()]:
            raise ValueError("C2.1 history must contain each full position exactly once")
        pnl = defaultdict(float)
        for sale in data["exit_legs"]:
            pnl[sale["position_id"]] += sale["gross_pnl"]
        for (pid, loss), entry in zip(closed, entries.values()):
            if not isclose(float(loss), max(0, -pnl[pid]/entry["quantity"]), abs_tol=1e-8):
                raise ValueError("C2.1 gross position loss differs from settled sales")

    rules = engine.avoid_rule_set
    original = Rules(csv_path=str(rules.csv_path))
    focus = {Rules.HISTORY, Rules.WEAK, Rules.UPPER, Rules.HIGH_ATR}
    targets = {r.applies_to_entry_rule for r in original.active_rows if r.avoid_rule_id in focus}
    decisions = data["rule_decisions"] = []
    observed = set()
    for audit, tick, action, allowed, ids in trader.c21_audits:
        target = audit.matched_entry_rule_id
        if target not in targets:
            continue
        key = audit.entry_decision_id
        observed.add(key)
        f = audit.features
        def evaluate(rows):
            d = rows.evaluate(f, matched_entry_rule_id=target, base_lots=audit.base_lots, detailed=False)
            matched = d.telemetry["avoid_rule_funnel"]["matched_rule_ids"]
            return d, [r.avoid_rule_id for r in rows.active_rows
                       if r.action == "BLOCK" and r.avoid_rule_id in matched]
        before, blocks0 = evaluate(original)
        after, blocks = evaluate(rules)
        if after.action != action or list(after.matched_rule_ids) != list(ids or ()):
            raise ValueError(f"Decision audit mismatch at tick {tick}")
        decisions.append(dict(
            entry_decision_id=key, engine_tick=tick, timestamp=audit.timestamp.isoformat(),
            entry_rule=target, original_action=before.action, actual_action=action,
            original_blocks="|".join(blocks0), actual_blocks="|".join(blocks),
            removed_blocks="|".join(x for x in blocks0 if x not in blocks),
            added_blocks="|".join(x for x in blocks if x not in blocks0),
            warnings="|".join(after.warning_rule_ids), permission_allowed=allowed,
            executed=key in entries, position_id=entries.get(key, {}).get("position_id"),
            adverse_per_trade_last5=f.adverse_per_trade_last5,
            adverse_per_position_last5=f.adverse_per_position_last5,
            ema_gap_delta_last5=f.ema_gap_delta_last5, atr_relative_delta5=f.atr_relative_delta5,
            fast_slope_atr=f.fast_slope_atr, recent_high_distance_atr=f.recent_high_distance_atr,
            session_high_distance=f.adverse_points_session_high, ema_gap_over_atr=f.ema_gap_over_atr,
            entry_atr=f.entry_atr, drift30=f.signed_drift_fraction_30s,
            price_range_position_180s=f.price_range_position_180s,
            entry_atr_to_median_180s=f.entry_atr_to_median_180s,
            session_high_drawdown=f.session_high_drawdown))
    if any(k not in observed for k, entry in entries.items() if entry["entry_rule"] in targets):
        raise ValueError("Missing decision evidence for a target entry")


def replay(cfg, source, rules, books):
    return reference.replay(cfg, source, rules, books, RESERVE,
                            after_session=collect if cfg.get("gate_c21") else None)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def code_hash():
    # Reject a mixed-engine resume, even when the frozen flags still match.
    root = Path(__file__).resolve().parents[1]
    files = [root / "tools" / f"gate_{name}.py" for name in ("b32", "b33", "c13", "c21")]
    for folder in ("core", "live", "utils", "config"):
        files.extend((root / folder).rglob("*.py"))
    digest = sha256()
    for path in sorted(files):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def verify(data, source, rules, cfg, books):
    s, = data["sessions"]
    expected = dict(run_profile="FILE_PAPER", source_sha256=source["sha256"],
                    source_file=Path(source["path"]).name, side=source["side"],
                    case_id=cfg["gate_b32_case"], config_hash=batch.calculate_config_hash(cfg),
                    entry_rules_sha256=rules["entry"], avoid_rules_sha256=rules["avoid"],
                    session_log_source="complete_capture_v1", entry_diagnostics_complete=True,
                    accepted_entries=len(data["entry_sizing"]), committed_tp1=len(data["tp1_ratchet"]),
                    sizing_distance_points=13, base_sl_points=12, tp1_allowance_points=0,
                    **{k: v for k, v in cfg["gate_c13"].items() if k != "side"})
    for key, value in expected.items():
        if s.get(key) != value:
            raise ValueError(f"Unexpected {key} for {source['path']} ({s.get('workbook')})")
    book = books / s["workbook"]
    if book.parent != books or batch.file_hash(book) != s["workbook_sha256"]:
        raise ValueError(f"Workbook changed: {book}")
    batch.verify_trades(data["entry_sizing"], data["tp1_ratchet"], data["exit_legs"], 0)
    for entry in data["entry_sizing"]:
        if (entry["reserve_points"] != RESERVE or entry["over_daily_at_13"] or entry["over_trade_at_13"]
                or not isclose(entry["loss_at_13"], entry["sizing_loss"], abs_tol=1e-6)
                or entry["sizing_loss"] > min(entry["daily_remaining"], entry["per_trade_budget"]) + 1e-6):
            raise ValueError(f"Inconsistent 13-point risk evidence: {book}")


def baseline(source, rules, cfg):
    path = Path(source["baseline"])
    if batch.file_hash(path) != source["baseline_sha256"]:
        raise ValueError(f"Changed C1.3 record: {path}")
    data = read(path)
    verify(data, source, rules, cfg, path.parents[1] / "Workbooks")
    return data


def plan(*, fresh=False, dec14_only=False):
    sources = []
    if not dec14_only:
        # Reuse C1.3's exact Astra membership, rule and source validation.
        reviewed = reference.plan(SETTINGS["archive"], None, quiet=True)
        sources = [dict(s, cohort=ASTRA) for s in reviewed["sources"]]
        if not fresh:
            directory = SETTINGS["reference"]
            if not (directory / reference.ANALYSIS_ZIP).is_file() or read(directory / "plan.json") != reviewed:
                raise ValueError("C1.3 reference differs. Use --fresh-baseline for a new replay.")
            for n, source in enumerate(sources, 1):
                cfg = build_case(Path(source["path"]), "R0")
                record = directory / cfg["gate_b32_case"] / "Sessions" / f"{n:03}.json"
                source.update(baseline=str(record), baseline_sha256=batch.file_hash(record))
                baseline(source, reviewed["rules"], cfg)
    for name, digest in SETTINGS["oos_sources"].items():
        path = SETTINGS["oos_dir"] / name
        if batch.file_hash(path) != digest:
            raise ValueError(f"Changed December 14 recording: {path}")
        sources.append(dict(path=str(path), sha256=digest, cohort=DEC14,
                            side=reference.recording_side(path)))
    if len({s["sha256"] for s in sources}) != len(sources):
        raise ValueError("Duplicate source across cohorts")
    fingerprints = {}
    for s in sources:
        group = s["cohort"] + "_" + s["side"]
        if group in fingerprints:
            continue
        fingerprints[group] = {}
        for case in CASES:
            cfg = build_case(Path(s["path"]), case, s["cohort"])
            epe = EmpiricalEntryPermission(cfg)
            if not epe.avoid_rule_set:
                raise ValueError("AvoidRules must be enabled")
            fingerprints[group][case] = batch.calculate_config_hash(cfg)
    snap = batch.capture_enabled_rules(cfg)
    rules = {k: snap[k]["sha256"] for k in ("entry", "avoid")}
    if not all(rules.values()) or (not dec14_only and rules != reviewed["rules"]):
        raise ValueError("Missing or changed rule files")
    return dict(study="C2.1", cases=list(CASES), reserve_points=RESERVE,
                fresh=fresh, dec14_only=dec14_only, sources=sources, rules=rules,
                code_sha256=code_hash(), first_config_per_side=fingerprints)


def origin(case, source):
    if case == "R0" and "baseline" in source:
        return "C1.3"
    return "R3" if effective(case, source["side"]) != case else "replay"


def checkpoint(root, case, number):
    return root / case / "Sessions" / f"{number:03}.json"


def checksum(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def restore(root, case, n, src, rules, cfg):
    record = checkpoint(root, case, n)
    data = read(record)
    s, = data["sessions"]
    saved = s.pop("evidence_sha256")
    if saved != checksum(data) or s["variant"] != case or s["origin"] != origin(case, src):
        raise ValueError(f"Saved evidence changed: {record}")
    folder = (Path(src["baseline"]).parents[1] if s["origin"] == "C1.3"
              else root / effective(case, src["side"]))
    verify(data, src, rules, cfg, folder / "Workbooks")
    return data


def run(root, manifest):
    logging.basicConfig(level=logging.INFO, handlers=[logging.NullHandler()])
    logging.getLogger().setLevel(logging.INFO)
    rules = manifest["rules"]
    total = len(manifest["sources"]) * len(CASES)
    for n, src in enumerate(manifest["sources"], 1):
        path = Path(src["path"])
        if batch.file_hash(path) != src["sha256"]:
            raise ValueError(f"Recording changed during batch: {path}")
        for i, case in enumerate(CASES, 1):
            record = checkpoint(root, case, n)
            cfg = build_case(path, case, src["cohort"])
            if record.is_file():
                restore(root, case, n, src, rules, cfg)
                continue
            source = origin(case, src)
            index = (n - 1)*len(CASES) + i
            print(f"[{index}/{total}] {src['cohort']} {case} ({source}) {path.name}", flush=True)
            if source == "C1.3":
                data = baseline(src, rules, cfg)
            elif source == "R3":
                data = restore(root, "R3", n, src, rules, cfg)
            else:
                books = root / case / "Workbooks"
                books.mkdir(parents=True, exist_ok=True)
                data = replay(cfg, src, rules, books)
                verify(data, src, rules, cfg, books)
                gc.collect()
            session, = data["sessions"]
            session.update(variant=case, cohort=src["cohort"], origin=source)
            session["evidence_sha256"] = checksum(data)
            record.parent.mkdir(parents=True, exist_ok=True)
            batch.save_json(record, data)
    if code_hash() != manifest["code_sha256"]:
        raise ValueError("Engine or runner changed during the batch")
    package(root, manifest)


def summaries(tables):
    # Keep the actual workbook case and configuration hash. "policy" is the
    # comparison label, including the explicit PE alias for R4.
    sessions = {s["recording"]: s for s in tables["sessions"]}
    for rows in tables.values():
        for row in rows:
            s = sessions[row["recording"]]
            row.update(cohort=s["cohort"], policy=s["variant"], origin=s["origin"],
                       effective_policy=effective(s["variant"], s["side"]))
    result = dict(position_points=[], bot_summary=[], by_recording=[])
    for cohort in sorted({s["cohort"] for s in sessions.values()}):
        group = {key: [r for r in rows if r["cohort"] == cohort] for key, rows in tables.items()}
        report = reference.summaries(group)
        points = report["position_points"]
        for p in points:
            p["date"] = p["entry_time"][:10]
            p["fast_tp2"] = p["tp2"] and not p["slow_tp2"]
            p["initial_bsl"] = p["final_reason"] == "Base SL" and not p["tp1"]
            p["ratchet_bsl"] = p["final_reason"] == "Base SL" and p["tp1"]
            p["loss_band"] = loss_band(p["gross_points"])
        result["position_points"].extend(points)
        for s in group["sessions"]:
            result["by_recording"].append({k: s[k] for k in (
                "cohort", "recording", "side", "policy", "source_file", "positions",
                "gross_points", "net_points", "fees", "net_pnl", "tp2", "slow_tp2",
                "daily_warning", "daily_paused", "last_tick")})
        for r in report["bot_summary"]:
            selected = [p for p in points if p["side"] == r["side"] and
                        (r["group"] == "all" or p["first_trade"] == (r["group"] == "first"))]
            by_recording = defaultdict(float)
            for p in selected:
                by_recording[p["recording"]] += p["net_pnl"]
            r.update(cohort=cohort, effective_policy=effective(r["policy"], r["side"]),
                     fast_tp2=sum(p["fast_tp2"] for p in selected),
                     initial_bsl=sum(p["initial_bsl"] for p in selected),
                     ratchet_bsl=sum(p["ratchet_bsl"] for p in selected),
                     cts1=sum(p["final_reason"].startswith("CTS1") for p in selected),
                     cts2=sum(p["final_reason"].startswith("CTS2") for p in selected),
                     fees_inr=fsum(p["fee_points"]*p["quantity"] for p in selected),
                     worst_position_points=min((p["gross_points"] for p in selected), default=None),
                     worst_position_inr=min((p["net_pnl"] for p in selected), default=None),
                     worst_session_inr=min((by_recording[s["recording"]] for s in group["sessions"]
                                            if s["side"] == r["side"]), default=None))
            for band in ("0_to_2", "2_to_4", "4_to_6", "6_to_9", "9_to_12", "12_plus"):
                r["loss_" + band] = sum(p["loss_band"] == band for p in selected)
            result["bot_summary"].append(r)
    return result


def loss_band(gross):
    loss = -round(gross, 8)
    if loss <= 0:
        return ""
    for bound, name in ((2, "0_to_2"), (4, "2_to_4"), (6, "4_to_6"), (9, "6_to_9"), (12, "9_to_12")):
        if loss < bound:
            return name
    return "12_plus"


def compare_pair(base, test, cohort, side):
    def select(case, key):
        return [r for r in case[key] if r["cohort"] == cohort and r["side"] == side]

    def indexed(case):
        rows = select(case, "position_points")
        result = {(r["recording"], r["entry_tick"]): r for r in rows}
        if len(result) != len(rows) or any(tick <= 0 for _, tick in result):
            raise ValueError("Missing or ambiguous entry tick")
        return result

    old, new = indexed(base), indexed(test)
    orig, current = [next(r for r in select(c, "bot_summary") if r["group"] == "all")
                     for c in (base, test)]
    header = dict(cohort=cohort, side=side, reference=orig["policy"], policy=current["policy"],
                  effective_policy=current["effective_policy"])
    changes = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key, {}), new.get(key, {})
        if not a or not b:
            status = "added" if b else "missing"
        elif (a["final_time"], a["final_reason"], round(a["gross_points"], 8)) != (
                b["final_time"], b["final_reason"], round(b["gross_points"], 8)):
            status = "changed_exit"
        elif a["quantity"] != b["quantity"]:
            status = "resized"
        else:
            status = "unchanged"
        entry = a or b
        other = new if not b else old
        overlap = (next((p["entry_tick"] for p in other.values() if p["recording"] == key[0]
                         and p["entry_tick"] < key[1] and p["final_time"] > entry["entry_time"]), None)
                   if not (a and b) else None)
        row = dict(**header, recording=key[0], source_file=entry["source_file"], entry_tick=key[1],
                   entry_time=entry["entry_time"], status=status, other_open_entry_tick=overlap)
        for prefix, trade in (("ref_", a), ("case_", b)):
            for k in ("entry_rule", "first_trade", "quantity", "tp1", "fast_tp2", "slow_tp2",
                      "final_time", "final_reason", "gross_points", "net_points", "net_pnl"):
                row[prefix + k] = trade.get(k)
        for k in ("gross_points", "net_points", "net_pnl"):
            row["delta_" + k] = b.get(k, 0) - a.get(k, 0)
        changes.append(row)
    common = old.keys() & new.keys()
    totals = dict(**header, matched=len(common), added=len(new)-len(common), missing=len(old)-len(common),
                  resized=sum(old[k]["quantity"] != new[k]["quantity"] for k in common))
    for name in ("tp1", "fast_tp2", "slow_tp2", "tp2"):
        kept = sum(old[k][name] and new[k][name] for k in common)
        totals.update({name+"_reference": orig[name], name+"_retained": kept,
                       name+"_lost": orig[name]-kept, name+"_gained": current[name]-kept})
    for k in (*reference._totals([]), "initial_bsl", "ratchet_bsl", "cts1", "cts2", "fees_inr"):
        totals["delta_"+k] = current[k]-orig[k]
    by_day = defaultdict(float)
    for r in changes:
        by_day[r["entry_time"][:10]] += r["delta_net_pnl"]
    if not isclose(fsum(by_day.values()), totals["delta_net_pnl"], abs_tol=1e-6):
        raise ValueError("Matched positions do not reconcile with session changes")
    totals.update(improved_days=sum(d > 1e-6 for d in by_day.values()),
                  worse_days=sum(d < -1e-6 for d in by_day.values()),
                  delta_inr_ex_best_day=totals["delta_net_pnl"]-max([0, *by_day.values()]))
    return totals, changes


def comparisons(cases):
    result = dict(summary=[r for case in cases for r in case["bot_summary"]],
                  comparison=[], trade_changes=[], sessions=[r for case in cases for r in case["by_recording"]])
    for group in cases[0]["bot_summary"]:
        if group["group"] != "all":
            continue
        for a, b in ((0, 1), (0, 2), (0, 3), (0, 4), (1, 3), (2, 3), (3, 4)):
            totals, rows = compare_pair(cases[a], cases[b], group["cohort"], group["side"])
            result["comparison"].append(totals)
            result["trade_changes"].extend(rows)
    return result


def package(root, manifest):
    batch.summarize(root, manifest, archive_name=ANALYSIS_ZIP, extra_tables=("rule_decisions",),
                    summary_rows=summaries, comparison_rows=comparisons)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=SETTINGS["output"])
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument("--resume", type=Path, help="Exact batch directory")
    resume.add_argument("--resume-latest", action="store_true", help="Newest unfinished batch")
    parser.add_argument("--check", action="store_true", help="Verify inputs without starting a batch")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--fresh-baseline", action="store_true", help="Replay Astra R0 instead of using C1.3")
    scope.add_argument("--dec14-only", action="store_true", help="Only the separate two-file diagnostic")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ANALYSIS_ZIP)
        if root is None:
            print(f"No unfinished Gate C2.1 batch in {output}. No new batch started.")
            return
    saved = None
    if root is not None:
        print(f"Selected run: {root}", flush=True)
        if (root / ANALYSIS_ZIP).is_file():
            print("Batch already complete.")
            return
        saved = read(root / "plan.json")
        if (saved.get("study") != "C2.1" or (args.fresh_baseline and not saved["fresh"])
                or (args.dec14_only and not saved["dec14_only"])):
            raise ValueError("The requested options conflict with the saved C2.1 batch")
        args.fresh_baseline, args.dec14_only = saved["fresh"], saved["dec14_only"]
    manifest = plan(fresh=args.fresh_baseline, dec14_only=args.dec14_only)
    if saved is not None and saved != manifest:
        raise ValueError("Code, rules, settings or inputs changed. Refusing to mix results.")
    print("C2.1 | R0 R1 R2 R3 R4 | 12-point BSL | 13 points plus charges for sizing")
    for cohort in (ASTRA, DEC14):
        sources = [s for s in manifest["sources"] if s["cohort"] == cohort]
        if sources:
            counts = Counter(origin(case, s) for s in sources for case in CASES)
            sides = Counter(s["side"] for s in sources)
            print(f"{cohort}: CE {sides['CE']}, PE {sides['PE']} | {counts['replay']} replays, "
                  f"{counts['C1.3']} C1.3 references, {counts['R3']} identical PE results reused")
    if args.check:
        if root:
            for n, src in enumerate(manifest["sources"], 1):
                for case in CASES:
                    if checkpoint(root, case, n).is_file():
                        cfg = build_case(Path(src["path"]), case, src["cohort"])
                        restore(root, case, n, src, manifest["rules"], cfg)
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
        print("Stopped. Resume with --resume-latest after this process exits.")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
