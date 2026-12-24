"""Gate E1. Replay the same 176 recordings with APPLE warnings and vetoes.

From AppleMango use python -B -m myQuant.tools.gate_e1 --check, then omit
--check to run. Press Ctrl+C once to stop after the current session. Resume
with --resume-latest. The dedicated Gate Apple research adapter is never used.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
import gc
from hashlib import sha256
import json
import logging
from math import fsum
from pathlib import Path
import signal

from openpyxl import load_workbook

from myQuant.config.defaults import GATE_APPLE, GATE_B32, RUNTIME_DATA_DIR
from myQuant.core.empirical_entry_permission import EmpiricalEntryPermission
from myQuant.core.metric_failure_exit import rules_path
from myQuant.tools import gate_b32 as batch, gate_c21 as review
from myQuant.utils.config_helper import RunProfile, create_config_from_defaults, validate_and_freeze_config

OUTPUT = RUNTIME_DATA_DIR / "GateE1"
INPUT = OUTPUT / "Inputs_176"
CATALOG = Path(__file__).with_name("gate_apple_sources.csv")
ARCHIVE = "GateE1_analysis.zip"
CASES = {"E1_BASELINE": False, "E1_PROTECTION": True}
APPLE = GATE_APPLE["parameters"]["apple_target"]


def build_case(path, case):
    """Use a fresh ordinary FILE_PAPER profile, without any study sizing override."""
    cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
    cfg["file_apple_protection"] = CASES[case]
    cfg["gate_b32_case"] = case  # Existing workbook case label only.
    cfg["data_source"]["filepath"] = str(path)
    cfg["capital"]["dummy_capital"] = GATE_B32["dummy_capital"]
    nifty = cfg["instrument_mappings"]["NIFTY"]
    cfg["instrument"].update(instrument_type="NIFTY", symbol="DataFile", token="0",
                             lot_size=nifty["lot_size"], tick_size=nifty["tick_size"])
    cfg["logging"].update(console_output=False, log_to_file=False, json_event_log=False, verbosity="INFO")
    return validate_and_freeze_config(cfg)


def code_hash():
    return sha256((review.code_hash() + batch.file_hash(__file__)).encode()).hexdigest()


def plan():
    with CATALOG.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    files = {p.name: p.resolve() for p in INPUT.glob("*.csv")}
    names = [Path(r["relative_path"]).name for r in rows]
    if (len(rows) != 176 or len(set(names)) != 176 or len({r["sha256"] for r in rows}) != 176
            or Counter(r["side"] for r in rows) != {"CE": 94, "PE": 82}
            or set(names) != files.keys()):
        raise ValueError(f"Expected the exact 176 reviewed CSVs in {INPUT}. "
                         f"Missing: {sorted(set(names)-files.keys())[:3]}, extra: {sorted(files.keys()-set(names))[:3]}")
    sources = []
    for name, row in zip(names, rows):
        path = files[name]
        if batch.file_hash(path) != row["sha256"]:
            raise ValueError(f"Changed recording: {path}")
        sources.append(dict(path=str(path), sha256=row["sha256"], side=row["side"],
                            study_id=int(row["study_id"])))

    configs = {case: build_case(sources[0]["path"], case) for case in CASES}
    for case, cfg in configs.items():
        if EmpiricalEntryPermission(cfg).file_apple_protection is not CASES[case]:
            raise ValueError(f"Incorrect APPLE setting for {case}")
    base = configs["E1_BASELINE"]
    risk = base["risk"]
    if (base["capital"]["dummy_capital"] != 300_000 or "gate_c13" in base
            or risk["risk_per_trade_percent"] != 10 or risk["daily_loss_limit_percent"] != 5
            or risk["first_trade_lots"] != 2 or not risk["base_sl_enabled"] or risk["base_sl_points"] != 12
            or not risk["asl_ratchet_enabled"] or risk["asl_tp1_risk_reduction_pct"] != 100
            or not risk["cascading_cts_enabled"] or tuple(risk["cts_timers_seconds"]) != (75, 75)
            or not risk["use_trail_stop"] or tuple(risk["tp_points"]) != (2, 5)
            or tuple(risk["tp_percents"]) != (.5, .5)
            or batch.session_exit_cutoff(base["session"]).isoformat() != "15:10:00"):
        raise ValueError("FILE_PAPER defaults have diverged from the reviewed E1 baseline")
    snap = batch.capture_enabled_rules(base)
    return dict(study="E1", cases=CASES, sources=sources, code_sha256=code_hash(),
                rules={k: snap[k]["sha256"] for k in ("entry", "avoid")},
                # The exit snapshot SHA is per-config, including the CSV path and switch.
                # Bind the actual exit CSV separately from each session's config hash.
                exit_csv_sha256=batch.file_hash(rules_path(base)),
                config_hashes={k: batch.calculate_config_hash(c) for k, c in configs.items()})


def read_decisions(book, entries):
    """Read completed logs off the trading path. A timestamp alone cannot identify a tick."""
    selected, fills = [], {r["entry_decision_id"]: r for r in entries}
    seen = set()
    wb = load_workbook(book, read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in wb:
            if sheet.title != "SessionLog" and not sheet.title.startswith("SessionLog "):
                continue
            for cells in sheet.values:
                if "[EPE_RULE_FUNNEL] " not in str(cells[0]):
                    continue
                line = "".join(str(c) for c in cells if c is not None)
                if '"selected_rule_id":null' in line and '"permission_allowed":false' in line:
                    continue
                event = json.loads(line.split("[EPE_RULE_FUNNEL] ", 1)[1])
                key = event["entry_decision_id"]
                tick = event["engine_tick"]
                if key in fills:
                    if key in seen or not event["permission_allowed"] or tick <= 0:
                        raise ValueError(f"Ambiguous entry in {book}: {key}")
                    fills[key]["entry_tick"] = tick
                    seen.add(key)
                metrics = event.get("apple_preentry") or {}
                selected.append(dict(
                    entry_decision_id=key, engine_tick=tick, timestamp=event["timestamp"],
                    entry_rule=event["selected_rule_id"], allowed=event["permission_allowed"],
                    executed=key in fills, reason=event["reason"],
                    warnings="|".join(event.get("avoid_warning_rule_ids") or ()),
                    activity_10s=metrics.get("pre_entry_activity_10s"),
                    efficiency_180s=metrics.get("recovery_efficiency_180s"),
                    weakness_votes=metrics.get("preceding_weakness_votes")))
    finally:
        wb.close()
    if len(seen) != len(entries):
        raise ValueError(f"Unmatched entry decisions in {book}")
    return selected


def replay(cfg, source, rules, books):
    # batch.replay removes playback sleeps, exports full logs and reconciles
    # settlement, fees, risk limits and TP1. No synthetic history or reused runs.
    data = batch.replay(cfg, source, rules, books, 0)
    session, = data["sessions"]
    decisions = read_decisions(books / session["workbook"], data["entry_sizing"])
    data["decisions"] = decisions
    reasons = Counter(r["reason"] for r in decisions)
    session.update(side=source["side"], study_id=source["study_id"], policy=cfg["gate_b32_case"],
                   file_apple_protection=cfg["file_apple_protection"],
                   veto_1d=reasons["AVOID_RULE_BLOCK:APPLE_1D"], veto_2c=reasons["AVOID_RULE_BLOCK:APPLE_2C"])
    if not cfg["file_apple_protection"] and (session["veto_1d"] or session["veto_2c"]):
        raise ValueError("An APPLE veto fired in the baseline")
    session["evidence_sha256"] = review.checksum(data)
    return data


def verify(data, cfg, source, books):
    s, = data["sessions"]
    signed = dict(data, sessions=[{k: v for k, v in s.items() if k != "evidence_sha256"}])
    book = books / s["workbook"]
    if (s["evidence_sha256"] != review.checksum(signed) or s["case_id"] != cfg["gate_b32_case"]
            or s["config_hash"] != batch.calculate_config_hash(cfg) or s["source_sha256"] != source["sha256"]
            or s["file_apple_protection"] != cfg["file_apple_protection"]
            or book.parent != books or not book.is_file() or batch.file_hash(book) != s["workbook_sha256"]):
        raise ValueError(f"Changed or incomplete E1 checkpoint for {book}")


def summaries(tables):
    """One row per BUY. Weight every partial exit by its actual quantity."""
    sales = defaultdict(list)
    for leg in tables["exit_legs"]:
        sales[leg["recording"], leg["position_id"]].append(leg)
    positions = []
    for entry in tables["entry_sizing"]:
        legs = sales.pop((entry["recording"], entry["position_id"]))
        final = legs[-1]
        qty = entry["quantity"]
        gross = fsum(t["gross_pnl"] for t in legs) / qty
        net = fsum(t["net_pnl"] for t in legs)
        tp1 = legs[0]["exit_reason"] == "Take Profit 1"
        tp2 = final["exit_reason"] == "Take Profit 2"
        seconds = ((datetime.fromisoformat(final["exit_time"]) -
                    datetime.fromisoformat(legs[0]["exit_time"])).total_seconds() if tp1 else None)
        positions.append(dict(entry, final_time=final["exit_time"], final_reason=final["exit_reason"],
                              gross_points=gross, fee_points=fsum(t["fees"] for t in legs)/qty,
                              net_points=net/qty, net_pnl=net, tp1=tp1, tp2=tp2, seconds_after_tp1=seconds,
                              slow_tp2=tp1 and tp2 and seconds > GATE_APPLE["parameters"]["fast_tp2_seconds"],
                              material_loss=not tp1 and round(gross, 8) <= -1, strong=round(net/qty, 8) >= 2))
    if sales:
        raise ValueError("Unmatched sales")
    return dict(position_points=positions, by_recording=tables["sessions"])


def comparison(cases):
    old, new = cases
    paired = []
    for a, b in zip(old["by_recording"], new["by_recording"], strict=True):
        if (a["source_sha256"], a["ticks"]) != (b["source_sha256"], b["ticks"]):
            raise ValueError(f"Unequal recording or replay length: {a['source_file']}")
        paired.append(dict(recording=a["recording"], source_file=a["source_file"], side=a["side"],
                           baseline_entries=a["accepted_entries"], protection_entries=b["accepted_entries"],
                           veto_1d=b["veto_1d"], veto_2c=b["veto_2c"], delta_net_pnl=b["net_pnl"]-a["net_pnl"]))
    totals, changes = [], []
    for side in ("ALL", "CE", "PE"):
        for scope in ("ALL", "APPLE"):
            groups = []
            for case, table in zip(CASES, cases):
                rows = [r for r in table["position_points"] if (side == "ALL" or r["side"] == side)
                        and (scope == "ALL" or r["entry_rule"] == APPLE)]
                slow = {(r["recording"], r["entry_tick"]) for r in rows if r["slow_tp2"]}
                summary = dict(side=side, scope=scope, case=case, positions=len(rows),
                               losses=sum(r["net_pnl"] < 0 for r in rows),
                               material_losses=sum(r["material_loss"] for r in rows),
                               material_loss_points=-fsum(r["gross_points"] for r in rows if r["material_loss"]),
                               gross_wins=fsum(max(0, r["gross_points"]) for r in rows),
                               gross_losses=fsum(min(0, r["gross_points"]) for r in rows),
                               gross_points=fsum(r["gross_points"] for r in rows),
                               net_points=fsum(r["net_points"] for r in rows), net_pnl=fsum(r["net_pnl"] for r in rows),
                               strong=sum(r["strong"] for r in rows), tp1=sum(r["tp1"] for r in rows),
                               tp2=sum(r["tp2"] for r in rows), slow_tp2=len(slow))
                totals.append(summary)
                groups.append((summary, slow))
            (a, prior), (b, after) = groups
            changes.append(dict(side=side, scope=scope, delta_net_points=b["net_points"]-a["net_points"],
                                delta_net_pnl=b["net_pnl"]-a["net_pnl"],
                                material_points_saved=a["material_loss_points"]-b["material_loss_points"],
                                slow_tp2_retained=len(prior & after), slow_tp2_lost=len(prior-after),
                                slow_tp2_gained=len(after-prior)))
    return dict(summary=totals, comparison=changes, paired_sessions=paired)


def run(root, manifest, *, check=False, stopping=lambda: False):
    total = len(manifest["sources"]) * len(CASES)
    done = 0
    for number, src in enumerate(manifest["sources"], 1):
        path = Path(src["path"])
        for case in CASES:
            if stopping():
                return False
            books = root / case / "Workbooks"
            record = root / case / "Sessions" / f"{number:03}.json"
            cfg = build_case(path, case)
            if record.exists():
                verify(review.read(record), cfg, src, books)
                done += 1
                continue
            if check:
                continue
            print(f"[{done+1}/{total}] {case} {path.name}", flush=True)
            books.mkdir(parents=True, exist_ok=True)
            if batch.file_hash(rules_path(cfg)) != manifest["exit_csv_sha256"]:
                raise ValueError("ExitRules changed during the batch")
            data = replay(cfg, src, manifest["rules"], books)
            verify(data, cfg, src, books)
            record.parent.mkdir(exist_ok=True)
            batch.save_json(record, data)
            done += 1
            s, = data["sessions"]
            print(f"  Saved {done}/{total} | {s['accepted_entries']} positions, "
                  f"1D {s['veto_1d']}, 2C {s['veto_2c']}, {s['elapsed_seconds']:.1f}s", flush=True)
            gc.collect()
    if check:
        print(f"Verified {done}/{total}. Remaining: {total-done}.")
        return True
    if stopping():
        return False
    if plan() != manifest or review.read(root / "plan.json") != manifest:
        raise ValueError("Inputs, rules, code or settings changed during E1")
    batch.summarize(root, manifest, archive_name=ARCHIVE, extra_tables=("decisions",),
                    summary_rows=summaries, comparison_rows=comparison)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true", help="Verify only, without starting a replay")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume-latest", action="store_true")
    group.add_argument("--resume", type=Path, help="Exact dated run folder")
    args = parser.parse_args(argv)
    output = args.output.resolve()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        root = batch.latest_incomplete(output, ARCHIVE)
        if root is None:
            print(f"No unfinished E1 run in {output}. No new batch started.")
            return
    if root:
        print(f"Selected run: {root}", flush=True)
        if (root / ARCHIVE).is_file():
            print("E1 already complete.")
            return
    manifest = plan()
    count = len(manifest["sources"])
    print(f"Gate E1 | {count} recordings | {count * len(CASES)} full FILE_PAPER replays")
    print("INR 300,000 | per trade 10%, daily 5% | ordinary sizing, no extra reserve | APPLE OFF then ON")
    if root and review.read(root / "plan.json") != manifest:
        raise ValueError("Code, settings, sources or rules changed. Refusing to mix results.")
    if args.check:
        if root:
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
        print("Stopping after the current session is saved. Please wait.", flush=True)

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        if not run(root, manifest, stopping=lambda: stop):
            print("Paused. Use --resume-latest to continue.")
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    main()
