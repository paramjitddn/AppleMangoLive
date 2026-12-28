"""Run the Gate B3.2 matrix with the regular FILE_PAPER engine and full workbooks.

From AppleMango run python -B -m myQuant.tools.gate_b32
Use --check for preflight. After an interruption use --resume-latest or
--resume <run-directory>. Repeat any custom input and output options.
"""
import argparse
import csv
from datetime import datetime
import gc
import io
import json
import logging
import math
from pathlib import Path
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import load_workbook

from myQuant.config.defaults import GATE_B32
from myQuant.live.paper_calibration import file_hash
from myQuant.live.rules_sheet import capture_enabled_rules
from myQuant.utils.config_helper import (
    RunProfile, calculate_config_hash, create_config_from_defaults, validate_and_freeze_config,
)
from myQuant.utils.time_utils import session_exit_cutoff


RUN_TIMESTAMP = "%Y%m%d_%H%M%S_%f"
ANALYSIS_ZIP = "GateB32_analysis.zip"


def latest_incomplete(output: Path, archive_name=ANALYSIS_ZIP) -> Path | None:
    """Select by launch timestamp, regardless of later changes to a folder."""
    for folder in sorted(output.glob("????????_??????_??????"), reverse=True):
        try:
            datetime.strptime(folder.name, RUN_TIMESTAMP)
        except ValueError:
            continue
        # summarize() publishes the final ZIP atomically after all sessions.
        # A .tmp file alone means that packaging must still finish.
        if (folder / "plan.json").is_file() and not (folder / archive_name).is_file():
            return folder
    return None


def build_case(path, percent, distance, *, study=None, settings=GATE_B32, sizing_study=None, avoid_study=None):
    """Only change the study settings before the normal validation/freeze."""
    cfg = create_config_from_defaults(RunProfile.FILE_PAPER)
    # Keep the historical study control independent of the GUI paper default.
    cfg["file_apple_protection"] = False
    capital = settings["dummy_capital"]
    cfg["capital"]["dummy_capital"] = capital
    # Keep full INFO capture inside each workbook and only progress on the console.
    cfg["logging"].update(console_output=False, log_to_file=False, json_event_log=False, verbosity="INFO")
    cfg["instrument"].update(instrument_type="NIFTY", symbol="DataFile")
    cfg["data_source"]["filepath"] = str(path)
    risk = cfg["risk"]
    risk.update(settings["risk"])
    base = risk["base_sl_points"]
    if not 0 <= distance < base:
        raise ValueError("TP1 allowance must be smaller than the initial stop distance")
    risk.update(risk_per_trade_percent=float(percent),
                asl_tp1_risk_reduction_pct=100.0 * (base - distance) / base)
    label = f"R{distance}"
    if study:
        cfg["gate_b33"] = study
        label = study["policy"]
    if sizing_study:
        cfg["gate_c13"] = sizing_study
        label = sizing_study["policy"]
    if avoid_study is not None:
        cfg["gate_c21"] = avoid_study
    cfg["gate_b32_case"] = f"RA8_{capital / 1000:g}K_{percent:02d}_{label}"
    frozen = validate_and_freeze_config(cfg)
    if (frozen["run_profile"], frozen["data_source"]["kind"], frozen["execution"]["kind"],
            frozen["capital"]["kind"]) != ("FILE_PAPER", "FILE", "PAPER", "DUMMY"):
        raise ValueError("Only local FILE_PAPER with dummy capital is allowed")
    return frozen


def recordings(archive, input_dir):
    if input_dir is not None:
        paths = sorted(input_dir.resolve().glob("*.csv"))
        return [(p, None) for p in paths]
    items = []
    with ZipFile(archive) as z, z.open("workbooks.csv") as f:
        for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            paths = json.loads(row["input_paths"])
            if row["run_profile"] != "FILE_PAPER" or len(paths) != 1:
                raise ValueError(f"Expected one FILE_PAPER source for {row['workbook']}")
            hashes = {k: row[k + "_rules_sha256"] for k in ("entry", "avoid")}
            items.append((Path(paths[0]).resolve(), hashes))
    return items


def plan(archive, input_dir, *, matrix=None, make_case=build_case, include=None, items=None):
    if items is None:
        items = recordings(archive, input_dir)
    if include is not None:
        items = [(p, hashes) for p, hashes in items if include(p)]
    if not items or len({p for p, _ in items}) != len(items):
        raise ValueError("Missing or repeated input recordings")
    matrix = GATE_B32["cases"] if matrix is None else matrix
    cases = [make_case(items[0][0], *case) for case in matrix]
    fingerprints = {c["gate_b32_case"]: calculate_config_hash(c) for c in cases}
    if len(fingerprints) != len(matrix):
        raise ValueError("Distinct cases required")
    snapshot = capture_enabled_rules(cases[0])
    rules = {k: snapshot[k]["sha256"] for k in ("entry", "avoid")}
    if not all(rules.values()):
        raise ValueError("RA8 needs both EntryRules and AvoidRules")
    sources = []
    for path, expected in items:
        if expected is not None and rules != expected:
            raise ValueError(f"EntryRules or AvoidRules differ from the archive for {path.name}")
        if not path.is_file() or path.suffix.lower() != ".csv" or not path.stat().st_size:
            raise ValueError(f"Missing or empty recording: {path}")
        sources.append(dict(path=str(path), sha256=file_hash(path)))
    return dict(cases=fingerprints, rules=rules, sources=sources)


def read_evidence(book, cfg, source, rules):
    wb = load_workbook(book, read_only=True, data_only=True)
    try:
        def rows(sheet):
            values = wb[sheet].values
            keys = next(values)
            return [dict(zip(keys, row)) for row in values]
        session, = rows("Run Metadata")
        entries = rows("Entry Sizing")
        ratchets = rows("TP1 Ratchet")
        if ("SessionLog" not in wb.sheetnames or "Config" not in wb.sheetnames
                or session.get("session_log_source") != "complete_capture_v1"
                or session.get("entry_diagnostics_complete") is not True):
            raise ValueError(f"Incomplete session log or diagnostics in {book}")
    finally:
        wb.close()
    expected = dict(config_hash=calculate_config_hash(cfg), case_id=cfg.get("gate_b32_case", "FILE_PAPER"),
                    source_sha256=source["sha256"], accepted_entries=len(entries),
                    committed_tp1=len(ratchets), entry_rules_sha256=rules["entry"],
                    avoid_rules_sha256=rules["avoid"])
    for key, value in expected.items():
        if session.get(key) != value:
            raise ValueError(f"Unexpected {key} in {book}")
    return session, entries, ratchets


def verify_trades(entries, ratchets, legs, distance):
    # No event is inferred from a price touch. Match against settlement.
    sold = {}
    tp1 = {}
    for leg in legs:
        pid = leg["position_id"]
        sold[pid] = sold.get(pid, 0) + leg["quantity"]
        if leg["exit_reason"] == "Take Profit 1":
            tp1[pid] = leg
    if sold != {r["position_id"]: r["quantity"] for r in entries}:
        raise ValueError("Accepted quantities do not reconcile with settled exits")
    if len(tp1) != len(ratchets) or set(tp1) != {r["position_id"] for r in ratchets}:
        raise ValueError("TP1 evidence does not reconcile with sales")
    for entry in entries:
        if (entry["binding"] == "unexplained" or entry["requested_lots"] is None
                or entry["approved_lots"] is None or not entry["entry_decision_id"]):
            raise ValueError(f"Incomplete sizing for {entry['position_id']}")
        if entry["estimated_bsl_loss"] > min(entry["daily_remaining"], entry["per_trade_budget"]) + 1e-6:
            raise ValueError("Entry loss exceeds its applicable risk budget")
    for row in ratchets:
        sale = tp1[row["position_id"]]
        if (sale["quantity"] != row["tp1_quantity"] or sale["exit_time"] != row["tp1_time"]
                or not math.isclose(sale["exit_price"], row["tp1_price"])
                or row["quantity"] != row["tp1_quantity"] + row["remaining_quantity"]):
            raise ValueError(f"TP1 settlement mismatch for {row['position_id']}")
        expected = distance(row) if callable(distance) else distance
        if row["remaining_quantity"] and not math.isclose(row["actual_allowance_points"], expected, abs_tol=1e-7):
            raise ValueError(f"Unexpected committed ratchet for {row['position_id']}")


def replay(cfg, source, rules, folder, distance, *, analyze=None, before_session=None, after_session=None):
    from myQuant.live.runtime_composition import PRODUCTION_FACTORIES, build_runtime_components
    from myQuant.live.trader import LiveTrader

    started = monotonic()
    trader = LiveTrader(cfg, build_runtime_components(cfg, PRODUCTION_FACTORIES), results_output_dir=folder)
    sim = trader.source.file_simulator
    sim.tick_delay = 0  # Skip playback sleeps only. The exchange timestamps drive the engine.
    try:
        if any(trader.rules_snapshot[k]["sha256"] != v for k, v in rules.items()):
            raise ValueError("Rule files changed during the batch")
        if before_session:
            before_session(trader)
        trader.start(run_once=False)
        pm = trader.position_manager
        if pm.positions or trader.finalization_errors or trader.completion_blockers or not trader.last_export_path:
            raise RuntimeError(f"Incomplete replay: {trader.finalization_errors}, {trader.completion_blockers}")
        if sim.index < len(sim.data) and trader.last_processed_time.time() < session_exit_cutoff(cfg["session"]):
            raise RuntimeError("Playback ended before the last tick or the session cutoff")
        book = Path(trader.last_export_path)
        session, entries, ratchets = read_evidence(book, cfg, source, rules)
        legs = [dict(position_id=t.position_id, entry_decision_id=t.entry_decision_id, trade_id=t.trade_id,
                     entry_time=t.entry_time.isoformat(), exit_time=t.exit_time.isoformat(),
                     entry_price=t.entry_price, exit_price=t.exit_price, quantity=t.quantity,
                     lot_size=t.lot_size, gross_pnl=t.gross_pnl, fees=t.commission, net_pnl=t.net_pnl,
                     exit_reason=t.exit_reason) for t in pm.completed_trades]
        verify_trades(entries, ratchets, legs, distance)
        status = pm.daily_risk.snapshot()
        session.update(workbook=book.name, workbook_sha256=file_hash(book), ticks=sim.index,
                       available_ticks=len(sim.data), last_tick=trader.last_processed_time.isoformat(),
                       daily_warning=status.get("warning"), daily_paused=status.get("paused"),
                       daily_remaining_end=status.get("remaining"), elapsed_seconds=round(monotonic() - started, 3),
                       tp2=sum(t["exit_reason"] == "Take Profit 2" for t in legs),
                       **{key: sum(t[key] for t in legs) for key in ("gross_pnl", "fees", "net_pnl")})
        data = dict(sessions=[session], entry_sizing=entries, tp1_ratchet=ratchets, exit_legs=legs)
        if analyze:
            analyze(cfg, data, sim)
        if after_session:
            trader.flush_entry_telemetry()
            after_session(trader, data)
        return data
    finally:
        trader.flush_entry_telemetry()
        capture = getattr(trader, "_session_log_capture", None)
        if capture is not None:
            capture.close()


def save_json(path, data):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data, indent=2, allow_nan=False), encoding="utf-8")
    pending.replace(path)


def summarize(root, manifest, *, archive_name=ANALYSIS_ZIP, extra_tables=(), summary_rows=None,
              comparison_rows=None):
    def write_table(path, rows, empty_columns, archive_folder=""):
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0] if rows else empty_columns))
            writer.writeheader()
            writer.writerows(rows)
        bundle.write(path, archive_folder + path.name)

    case_summaries = []
    target = root / archive_name
    with ZipFile(target.with_suffix(".tmp"), "w", ZIP_DEFLATED) as bundle:
        if summary_rows:
            bundle.write(root / "plan.json", "plan.json")
        for name in manifest["cases"]:
            folder = root / name
            analysis = folder / "Analysis"
            analysis.mkdir(exist_ok=True)
            tables = {key: [] for key in ("sessions", "entry_sizing", "tp1_ratchet", "exit_legs", *extra_tables)}
            for number in range(1, len(manifest["sources"]) + 1):
                data = json.loads((folder / "Sessions" / f"{number:03}.json").read_text(encoding="utf8"))
                session, = data["sessions"]
                common = dict(recording=number, case_id=name, source_file=session["source_file"])
                if "side" in session:
                    common.update(side=session["side"], policy=session["policy"])
                for key, rows in data.items():
                    tables[key].extend({**common, **row} for row in rows)
            if summary_rows:
                summary = summary_rows(tables)
                tables.update(summary)
                if comparison_rows:
                    case_summaries.append(summary)  # No raw tick paths retained.
            for key, rows in tables.items():
                write_table(analysis / f"{key}.csv", rows, common, f"{name}/")
        if comparison_rows:
            for key, rows in comparison_rows(case_summaries).items():
                write_table(root / f"{key}.csv", rows, ("policy", "reference"))
    target.with_suffix(".tmp").replace(target)
    print(f"Share this file: {target}")


def run_batch(settings, label, description, archive_name, prepare, make_case, run_one, package):
    """Shared local runner. Only a reconciled workbook and session are resumable."""
    parser = argparse.ArgumentParser(description=description)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--archive", type=Path, default=settings["archive"])
    inputs.add_argument("--input-dir", type=Path, help="Alternative folder of tick CSVs, without RA8 archive matching")
    parser.add_argument("--output", type=Path, default=settings["output"])
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument("--resume", type=Path, help="Existing dated run directory")
    resume.add_argument("--resume-latest", action="store_true",
                        help="Resume the newest unfinished batch in --output after the previous process stops")
    parser.add_argument("--check", action="store_true", help="Validate inputs, rules and settings without replay")
    args = parser.parse_args()
    root = args.resume.resolve() if args.resume else None
    if args.resume_latest:
        output = args.output.resolve()
        root = latest_incomplete(output, archive_name)
        if root is None:
            print(f"No unfinished {label} batch in {output}. No new batch started.")
            return
    if root is not None:
        print(f"Selected run: {root}", flush=True)
    manifest = prepare(args.archive, args.input_dir)
    count = len(manifest["sources"])
    total = count * len(manifest["cases"])
    print(f"{count} recordings, {total} FILE_PAPER runs. Cases: {', '.join(manifest['cases'])}")
    if root is not None:
        # Never fall back to an older run when the selected plan fails verification.
        if json.loads((root / "plan.json").read_text(encoding="utf8")) != manifest:
            raise ValueError("Inputs, settings or rules changed. Verify the original options or start a fresh batch.")
        print("Saved plan matches the current inputs, settings and rules.")
    if args.check:
        return
    if root is None:
        root = args.output.resolve() / datetime.now().strftime(RUN_TIMESTAMP)
        root.mkdir(parents=True)
        save_json(root / "plan.json", manifest)
    print(f"Run folder: {root}", flush=True)
    logging.basicConfig(level=logging.INFO, handlers=[logging.NullHandler()])
    logging.getLogger().setLevel(logging.INFO)
    index = 0
    for number, source in enumerate(manifest["sources"], 1):
        path = Path(source["path"])
        for percent, distance in settings["cases"]:
            index += 1
            cfg = make_case(path, percent, distance)
            name = cfg["gate_b32_case"]
            folder = root / name
            books = folder / "Workbooks"
            books.mkdir(parents=True, exist_ok=True)
            record = folder / "Sessions" / f"{number:03}.json"
            record.parent.mkdir(exist_ok=True)
            if record.exists():
                session, = json.loads(record.read_text(encoding="utf8"))["sessions"]
                if (session["config_hash"] != calculate_config_hash(cfg)
                        or session["source_sha256"] != source["sha256"]
                        or file_hash(books / session["workbook"]) != session["workbook_sha256"]):
                    raise ValueError(f"Saved result changed: {record}")
                continue
            print(f"[{index}/{total}] {name} {path.name}", flush=True)
            data = run_one(cfg, source, manifest["rules"], books, distance)
            save_json(record, data)
            summary, = data["sessions"]
            print(f"    {summary['accepted_entries']} entries, {summary['committed_tp1']} TP1, "
                  f"{summary['tp2']} TP2, net INR {summary['net_pnl']:.2f}, "
                  f"{summary['elapsed_seconds']:.1f} s", flush=True)
            gc.collect()
    package(root, manifest)


def main():
    run_batch(GATE_B32, "Gate B3.2", __doc__, ANALYSIS_ZIP, plan, build_case, replay, summarize)


if __name__ == "__main__":
    main()
