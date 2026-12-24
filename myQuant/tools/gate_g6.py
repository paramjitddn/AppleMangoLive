"""Gate G6. Sequential native F38-B equivalence against the signed F3.8C evidence.

python -B -m myQuant.tools.gate_g6 --check
Omit --check to run. Ctrl+C once finishes the current recording. Resume
with --resume-latest. This offline harness never changes the GUI launch lock.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
import gc
import io
import json
import logging
from math import fsum, isclose
from pathlib import Path
import signal
from time import monotonic
from zipfile import ZipFile, ZIP_DEFLATED

from myQuant.config.defaults import RUNTIME_DATA_DIR
from myQuant.core.metric_failure_exit import rules_path
from myQuant.live.paper_calibration import file_hash, paper_rows
from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, RuntimeComponents
from myQuant.live.trader import LiveTrader
from myQuant.tools import gate_b32 as batch, gate_c21 as review
from myQuant.tools import gate_f34a_report as report, gate_f38c as archive
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults, validate_and_freeze_config,
)

OUTPUT = RUNTIME_DATA_DIR / "GateG6"
REFERENCE = RUNTIME_DATA_DIR / "GateF38C" / "20261220_225411_556892" / "GateF38C_analysis.zip"
REFERENCE_SHA = "3f7416ae85aef8caca0cbfbea04802ebf30b3d8d134806a68f14dca4e68f1843"
NATIVE_SHA = "3f977ab674802f8d03e36f6c8f60801972d9538150f6f8a13d3150cdaa295f6a"
ARCHIVE = "GateG6_analysis.zip"
POLICY = "F38-B"


def build_case(path):
    cfg = create_config_from_defaults(RunProfile.FILE_PAPER, file_policy="F38-B")
    cfg["data_source"]["filepath"] = str(path)
    nifty = cfg["instrument_mappings"]["NIFTY"]
    cfg["instrument"].update(instrument_type="NIFTY", symbol="DataFile", token="0",
                             lot_size=nifty["lot_size"], tick_size=nifty["tick_size"])
    cfg["logging"].update(console_output=False, log_to_file=False, json_event_log=False, verbosity="INFO")
    return validate_and_freeze_config(cfg)


def paper_components(cfg):
    # Only this research command composes the preview. Use normal FILE_PAPER
    # components and never remove the file_policy from the frozen config.
    if (cfg["run_profile"], cfg["data_source"]["kind"], cfg["execution"]["kind"],
            cfg["capital"]["kind"], cfg.get("file_policy", {}).get("name")) != (
            "FILE_PAPER", "FILE", "PAPER", "DUMMY", POLICY):
        raise ValueError("Gate G6 requires native F38-B with a tick file and dummy capital")
    f = PRODUCTION_FACTORIES
    return RuntimeComponents(RunProfile.FILE_PAPER, f.file_source(cfg), f.paper_executor(cfg),
                             f.dummy_capital(cfg))


class ReplayTrader(LiveTrader):
    """Collect the existing worker's output instead of exporting 180 workbooks."""

    def _write_entry_diagnostic(self, timestamp, source, label, payload):
        if label != "EPE_RULE_FUNNEL":
            return
        if payload["selected_rule_id"] is None and not payload["permission_allowed"]:
            return  # Same population as the archived E1 decision log.
        recovery = payload.get("apple_recovery") or {}
        self.permissions.append(dict(
            entry_decision_id=payload["entry_decision_id"], engine_tick=payload["engine_tick"],
            timestamp=payload["timestamp"], entry_rule=payload["selected_rule_id"],
            allowed=payload["permission_allowed"], reason=payload["reason"],
            warnings="|".join(payload.get("avoid_warning_rule_ids") or ()),
            fraction=recovery.get("fraction"), allocation_reason=recovery.get("allocation_reason"),
            permission_lots=payload["permission_lots"]))


def replay(src, folder, rules):
    cfg = build_case(src["path"])
    started = monotonic()
    trader = ReplayTrader(cfg, paper_components(cfg), results_output_dir=folder)
    trader.permissions = []
    trader.skip_excel_export = True
    sim = trader.source.file_simulator
    sim.tick_delay = 0  # Only skip playback sleeps. No strategy or sizing hooks.
    try:
        if any(trader.rules_snapshot[k]["sha256"] != v for k, v in rules.items()):
            raise ValueError("Entry or avoidance rules changed")
        trader.start(run_once=False)
    finally:
        trader.flush_entry_telemetry()
    manager = trader.position_manager
    worker = trader._entry_telemetry_thread
    if (manager.positions or trader.finalization_errors or trader.completion_blockers
            or trader._entry_diagnostic_dropped or trader._entry_diagnostic_failed
            or trader.entry_telemetry_dropped or trader._entry_execution_telemetry_failed
            or not trader.entry_telemetry_queue.empty() or (worker and worker.is_alive())
            or (sim.index < len(sim.data) and trader.last_processed_time.time()
                < batch.session_exit_cutoff(cfg["session"]))):
        raise RuntimeError(f"{src['record']} incomplete replay or diagnostic loss. No checkpoint saved.")
    entries, ratchets = paper_rows(cfg, manager)
    fills = {e["entry_decision_id"]: e for e in entries}
    for event in trader.permissions:
        entry = fills.get(event["entry_decision_id"])
        event["executed"] = entry is not None
        if entry is not None:
            entry["fraction"] = event["fraction"]
    legs = [dict(position_id=t.position_id, entry_decision_id=t.entry_decision_id,
                 entry_time=t.entry_time.isoformat(), exit_time=t.exit_time.isoformat(),
                 entry_price=t.entry_price, exit_price=t.exit_price, quantity=t.quantity,
                 lot_size=t.lot_size, gross_pnl=t.gross_pnl, fees=t.commission,
                 net_pnl=t.net_pnl, exit_reason=t.exit_reason) for t in manager.completed_trades]
    status = manager.daily_risk.snapshot()
    session = dict(ticks=sim.index, available_ticks=len(sim.data),
                   last_tick=trader.last_processed_time.isoformat(),
                   daily_warning=status.get("warning"), daily_paused=status.get("paused"),
                   daily_remaining_end=status.get("remaining"),
                   elapsed_seconds=round(monotonic() - started, 3))
    return dict(session=session, decisions=trader.permissions, entry_sizing=entries,
                tp1_ratchet=ratchets, exit_legs=legs)

# Compare by engine tick, never by generated UUID or timestamp alone.
# The same entry can settle in several legs at an identical timestamp.
FIELDS = {
    "session": "ticks available_ticks last_tick daily_warning daily_paused daily_remaining_end",
    "decisions": "timestamp entry_rule allowed executed reason warnings",
    "positions": ("entry_time entry_price entry_rule first_trade requested_lots approved_lots "
                  "permission_lots lot_size quantity final_lots initial_stop zone fraction "
                  "ordinary_lots zone_lots zone_risk_budget zone_reserve_used daily_net_before "
                  "daily_remaining per_trade_budget sizing_loss sizing_fees premium points "
                  "gross_points net_points gross_pnl fees net_pnl material_loss slow_tp2 "
                  "fast_tp2 profitable_cts2"),
    "tp1_ratchet": ("tp1_time tp1_price tp1_quantity remaining_quantity adjusted_stop "
                    "actual_allowance_points cts2_expiry"),
    "exit_legs": "entry_time entry_price exit_time exit_price exit_reason quantity lot_size gross_pnl fees net_pnl",
}


def ledger(n, data):
    """Use the original equal-leg and quantity-weighted formulas for both paths."""
    entries, legs = data["entry_sizing"], data["exit_legs"]
    batch.verify_trades(entries, data["tp1_ratchet"], legs, 0)
    ticks = {e["position_id"]: e["entry_tick"] for e in entries}
    if len(ticks) != len(entries) or any(
            e["entry_decision_id"] != leg["entry_decision_id"]
            for e in entries for leg in legs if leg["position_id"] == e["position_id"]):
        raise ValueError("Ambiguous entry or exit ownership")
    fills = [(r["entry_decision_id"], r["engine_tick"], r["entry_rule"])
             for r in data["decisions"] if r["allowed"] and r["executed"]]
    if fills != [(e["entry_decision_id"], e["entry_tick"], e["entry_rule"]) for e in entries]:
        raise ValueError("Missing permission or unmatched entry")
    result = {"session": [data["session"]], "decisions": data["decisions"],
              "positions": report.positions(data, n, {"recording": n})}
    for name in ("tp1_ratchet", "exit_legs"):
        result[name] = [dict(row, entry_tick=ticks[row["position_id"]]) for row in data[name]]
    return result


def indexed(rows):
    occurrence = Counter()
    result = {}
    for row in rows:
        tick = row.get("entry_tick", row.get("engine_tick", 0))
        occurrence[tick] += 1
        result[tick, occurrence[tick]] = row
    return result


def equal(left, right):
    if type(left) in (int, float) and type(right) in (int, float):
        return isclose(left, right, rel_tol=0, abs_tol=1e-6)
    return type(left) is type(right) and left == right


def differences(record, expected, actual):
    for name, names in FIELDS.items():
        a, b = indexed(expected[name]), indexed(actual[name])
        for tick, ordinal in sorted(a.keys() | b.keys()):
            old, new = a.get((tick, ordinal)), b.get((tick, ordinal))
            for field in names.split() if old and new else ["presence"]:
                left, right = (old[field], new[field]) if old and new else (bool(old), bool(new))
                if not equal(left, right):
                    yield dict(record=record, table=name, tick=tick, occurrence=ordinal,
                               field=field, archived=left, native=right)


def totals(results):
    positions = [r for data in results for r in data["positions"]]
    return dict(recordings=len(results), ticks=sum(x["session"][0]["ticks"] for x in results),
                decisions=sum(len(x["decisions"]) for x in results),
                exit_legs=sum(len(x["exit_legs"]) for x in results),
                **report.summary(positions),
                **{k: fsum(p[k] for p in positions) for k in
                   ("gross_pnl", "fees", "net_pnl", "net_points", "zone_reserve_used")},
                quarter=sum(p["fraction"] == .25 for p in positions))


def fingerprint():
    # Include the native runtime, runner and comparison helpers, not test results.
    files = (__file__, report.__file__, archive.__file__, archive.f1.e1.__file__)
    return review.checksum([review.code_hash(), *[file_hash(path) for path in files]])


def inputs():
    if file_hash(REFERENCE) != REFERENCE_SHA:
        raise ValueError(f"Changed F38-B reference archive: {REFERENCE}")
    with ZipFile(REFERENCE) as z:
        plan = json.loads(z.read("plan.json"))
        def rows(name):
            return [r for r in csv.DictReader(io.StringIO(z.read(
                f"Analysis/{name}.csv").decode("utf-8-sig"))) if r["policy"] == POLICY]
        sessions = rows("sessions")
        fractions = {(r["record"], int(r["entry_tick"])): float(r["fraction"]) if r["fraction"]
                     else None for r in rows("positions")}
    sources = plan["sources"]
    cfg = build_case(sources[0]["path"])
    if (len(sources) != 180 or len({s["sha256"] for s in sources}) != 180
            or calculate_config_hash(cfg) != NATIVE_SHA):
        raise ValueError("Expected the frozen native F38-B configuration and 180 recordings")
    snap = batch.capture_enabled_rules(cfg)
    if (any(snap[k]["sha256"] != v for k, v in plan["rules"].items())
            or file_hash(rules_path(cfg)) != plan["exit_csv_sha256"]):
        raise ValueError("Entry, avoidance or exit rules differ from the F38-B archive")
    refs = []
    # The F38 ZIP indexes shared sessions. Read the signed decision/ratchet
    # checkpoints too, including the earlier runs which supplied unchanged paths.
    with ZipFile(archive.previous.REFERENCE) as f36:
        for n, (src, session) in enumerate(zip(sources, sessions, strict=True), 1):
            rec, origin = src["record"], session["origin"]
            if (rec != session["record"] or n != int(session["recording"])
                    or file_hash(src["path"]) != src["sha256"]):
                raise ValueError(f"Recording differs from archive: {rec} {src['path']}")
            if origin in archive.CASES:
                data = review.read(review.checkpoint(REFERENCE.parent, origin, n))
            else:
                data = archive.source_data(src, n, origin, f36)
            archive.signed(data, src, plan, session["evidence_sha256"])
            data["session"], = data["sessions"]
            for row in data["entry_sizing"]:
                row["fraction"] = fractions[rec, row["entry_tick"]]
            refs.append(ledger(n, data))
    summary = totals(refs)
    if (summary["decisions"], summary["trades"], summary["exit_legs"], summary["quarter"]) != (
            44167, 1003, 1814, 7):
        raise ValueError("Incomplete F38-B reference")
    manifest = dict(study="G6", policy=POLICY, reference_sha256=REFERENCE_SHA,
                    code_sha256=fingerprint(), native_config_sha256=NATIVE_SHA,
                    rules=plan["rules"], exit_csv_sha256=plan["exit_csv_sha256"],
                    sources=sources, expected=summary)
    return manifest, refs

def checkpoint(folder, n):
    return folder / "Sessions" / f"{n:03}.json"


def save(folder, n, token, data):
    payload = dict(run=token, recording=n, data=data)
    batch.save_json(checkpoint(folder, n), dict(payload, checksum=review.checksum(payload)))


def restore(folder, n, token):
    path = checkpoint(folder, n)
    payload = review.read(path)
    if (payload.pop("checksum", None) != review.checksum(payload)
            or payload.get("run") != token or payload.get("recording") != n):
        raise ValueError(f"Damaged or incompatible checkpoint: {path}")
    return ledger(n, payload["data"])


def publish(folder, manifest, actual, mismatches):
    summary = dict(status="DIFFERENCES" if mismatches else "MATCH",
                   differences=len(mismatches), archived=manifest["expected"], native=totals(actual))
    if not mismatches and any(not equal(v, summary["native"][k])
                              for k, v in summary["archived"].items()):
        raise ValueError("Totals disagree despite matching rows")
    counts = Counter(r["record"] for r in mismatches)
    target = folder / ARCHIVE
    pending = target.with_suffix(".tmp")
    with ZipFile(pending, "w", ZIP_DEFLATED) as z:
        z.write(folder / "plan.json", "plan.json")
        z.writestr("summary.json", json.dumps(summary, indent=2, allow_nan=False))

        def write(name, keys, rows):
            with z.open("Analysis/" + name + ".csv", "w") as stream:
                with io.TextIOWrapper(stream, encoding="utf-8-sig", newline="") as f:
                    writer = csv.DictWriter(f, keys.split(), extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)

        write("differences", "record table tick occurrence field archived native", mismatches)
        sources = manifest["sources"]
        write("sessions", "record side differences elapsed_seconds " + FIELDS["session"] +
              " trades gross_points net_points net_pnl",
              (dict(d["session"][0], record=s["record"], side=s["side"], differences=counts[s["record"]],
                    **totals([d])) for s, d in zip(sources, actual, strict=True)))
        for name in ("decisions", "positions", "tp1_ratchet", "exit_legs"):
            key = "engine_tick permission_lots allocation_reason" if name == "decisions" else "entry_tick"
            write(name, "record " + key + " " + FIELDS[name],
                  (dict(row, record=s["record"]) for s, d in zip(sources, actual, strict=True)
                   for row in d[name]))
    with ZipFile(pending) as z:
        if z.testzip() is not None:
            raise ValueError("Analysis ZIP could not be verified")
    pending.replace(target)
    print(f"{summary['status']} | {len(mismatches)} differences | {target}", flush=True)
    return 1 if mismatches else 0


def run(folder, manifest, refs, *, check=False, limit=None, stopping=lambda: False):
    token = review.checksum(manifest)
    sources = manifest["sources"]
    if review.read(folder / "plan.json") != manifest:
        raise ValueError("Saved plan differs from the current engine, settings, rules or sources")
    if (folder / ARCHIVE).exists():
        raise ValueError("This run is already complete")
    actual, mismatches = [], []
    fresh = 0
    for n, (src, reference) in enumerate(zip(sources, refs, strict=True), 1):
        path = checkpoint(folder, n)
        rec = src["record"]
        if path.is_file():
            result = restore(folder, n, token)
        else:
            if check or stopping() or (limit and fresh >= limit):
                break
            print(f"[{n}/{len(sources)}] {rec} {Path(src['path']).name}", flush=True)
            if file_hash(src["path"]) != src["sha256"]:
                raise ValueError(f"Changed recording: {rec}")
            raw = replay(src, folder, manifest["rules"])
            result = ledger(n, raw)
            if (file_hash(src["path"]) != src["sha256"]
                    or file_hash(rules_path(build_case(src["path"]))) != manifest["exit_csv_sha256"]):
                raise ValueError(f"Inputs changed during {rec}")
            save(folder, n, token, raw)
            fresh += 1
            gc.collect()
        actual.append(result)
        diff = list(differences(rec, reference, result))
        mismatches.extend(diff)
        if diff:
            print(f"  {rec} {len(diff)} differences. First: {diff[0]}", flush=True)
        elif not check:
            print(f"  {rec} matched | {len(result['positions'])} trades | "
                  f"{result['session'][0]['elapsed_seconds']:.1f}s", flush=True)
    print(f"{len(actual)}/{len(sources)} verified checkpoints | {fresh} new | "
          f"{len(mismatches)} differences", flush=True)
    if check:
        return int(bool(mismatches))
    if len(actual) < len(sources):
        print("Paused. Continue with --resume-latest.")
        return 0
    if (fingerprint() != manifest["code_sha256"] or file_hash(REFERENCE) != REFERENCE_SHA
            or review.read(folder / "plan.json") != manifest):
        raise ValueError("Engine, archive or plan changed before packaging")
    return publish(folder, manifest, actual, mismatches)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--check", action="store_true", help="Verify inputs without starting a replay")
    parser.add_argument("--max-sessions", type=int, help="Pause after this many new recordings")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", type=Path)
    group.add_argument("--resume-latest", action="store_true")
    args = parser.parse_args(argv)
    if args.max_sessions is not None and args.max_sessions < 1:
        parser.error("--max-sessions must be positive")
    output = args.output.resolve()
    folder = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        folder = batch.latest_incomplete(output, ARCHIVE)
        if folder is None:
            print("No unfinished Gate G6 run. No new sessions started.")
            return 0
    logging.basicConfig(level=logging.WARNING, handlers=[logging.NullHandler()])
    if folder:
        print(f"Selected run: {folder}", flush=True)
    print("Checking F38-B archive, frozen config, rules and 180 sources...", flush=True)
    manifest, refs = inputs()
    expected = manifest["expected"]
    print(f"Reference: {expected['decisions']} decisions, {expected['trades']} trades, "
          f"{expected['exit_legs']} exits across {expected['ticks']} ticks.")
    if folder is None:
        if args.check:
            print("Preflight passed. No sessions started.")
            return 0
        folder = output / datetime.now().strftime(batch.RUN_TIMESTAMP)
        (folder / "Sessions").mkdir(parents=True)
        batch.save_json(folder / "plan.json", manifest)
    print(f"Run folder: {folder}", flush=True)
    stop = False

    def interrupt(*_):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt
        stop = True
        print("Pause requested. Finishing this recording first.", flush=True)

    if not args.check:
        print("One recording at a time. Press Ctrl+C once to pause after a checkpoint.", flush=True)
    handler = signal.signal(signal.SIGINT, interrupt)
    try:
        return run(folder, manifest, refs, check=args.check, limit=args.max_sessions,
                   stopping=lambda: stop)
    finally:
        signal.signal(signal.SIGINT, handler)


if __name__ == "__main__":
    raise SystemExit(main())
