"""F3.4C. Replay only 7 October CE against the archived F34C decision path.

Run python -B -m myQuant.tools.gate_f34c in AppleMango. No production wiring.
The new policy belongs to this FILE_PAPER session only. Existing F3.4A runs
and their source hashes remain reproducible.
"""
import csv
from datetime import datetime
from itertools import islice
from math import fsum
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from myQuant.tools import gate_f34a as gate
from myQuant.tools.gate_f34a import batch, f1, review, rules

REFERENCE = gate.OUTPUT / "20261220_154355_080962"
PLAN_SHA = "9286fc04fe544223028b74376eaf6ff20e2a517d1f32fab19bebfc21aca62a59"
OUTPUT = gate.OUTPUT.parent / "GateF34C"
CASE = "F34C_REPEAT"
REPEAT = "F33F_REPEAT"
REASON = rules.BLOCK + REPEAT


def protected_config(path):
    config = f1.config_to_json_dict(gate.build_case(path, rules.C))
    config["gate_f34c"] = {"retain_f33f_on_repeat": True}
    return rules.validate_and_freeze_config(config)


def repeats_veto(previous, timestamp, price, tick, quotes):
    """Consecutive identical observations only, even across non-candidate ticks.

    The entry feature cache uses (timestamp, price). A repeated quote can
    turn the last raw price step into zero while leaving that cache intact.
    Never let that alone clear a real F33F veto. No tick is dropped.
    """
    if (previous["signal"] != rules.F or previous["action"] != "avoid"
            or previous["entry_price"] != price or previous["timestamp"] != timestamp.isoformat()):
        return False
    count = tick - previous["engine_tick"] + 1
    return (2 <= count <= len(quotes) and
            all(q[0] == timestamp and q[1] == price for q in islice(reversed(quotes), count)))


def install(trader):
    if (trader.config["gate_f34a"]["case"] != rules.C
            or trader.config["gate_f34c"]["retain_f33f_on_repeat"] is not True):
        raise ValueError("Expected protected F34C")
    rules.install(trader)  # Enforces protected file, dummy cash and paper execution.
    strategy = trader.strategy
    evaluate = strategy._size_new_entry
    trader.repeat_vetoes = []

    def protect(decision, timestamp, price):
        meta = decision.telemetry
        if (decision.allowed and meta.get("matched_entry_rule_id") == rules.PARENT
                and trader.parent_rows and trader.position_manager.entries_opened_on(timestamp)):
            try:
                previous = trader.parent_rows[-1]
                tick = trader.source.file_simulator.index
                if repeats_veto(previous, timestamp, price, tick, strategy._preentry_market_window.quotes):
                    if tick != trader._engine_tick_count + 1:
                        raise ValueError("Repeated observation is out of sync")
                    decision = strategy.entry_permission_engine._decision(
                        allowed=False, lots=0, bsl_points=decision.bsl_points, state="BLOCK",
                        reason=REASON, size_scalar=0., telemetry=dict(meta,
                            permission_source="AVOID_RULE", final_action="BLOCK", final_scalar=0.,
                            avoid_action="BLOCK", avoid_rule_ids=[REPEAT], avoid_reasons=[REPEAT]))
                    trader.repeat_vetoes.append(dict(engine_tick=tick, timestamp=timestamp.isoformat(),
                        entry_price=price, entry_decision_id=meta["entry_decision_id"],
                        original_tick=previous["engine_tick"], reason=REASON))
            except Exception as exc:
                trader.parent_error = exc
                raise
        # Existing vetoes pass through unchanged. The ordinary F34C path
        # evaluates every fresh opportunity and owns all sizing and exits.
        return evaluate(decision, timestamp, price)

    strategy._size_new_entry = protect


def collect(trader, data):
    rules.collect(trader, data)
    data["repeat_vetoes"] = trader.repeat_vetoes


def inputs():
    path = REFERENCE / "plan.json"
    if batch.file_hash(path) != PLAN_SHA:
        raise ValueError("Changed F3.4A plan")
    plan = review.read(path)
    src, = (s for s in plan["sources"] if s["record"] == "D11")
    cfg = protected_config(src["path"])
    if (src["side"] != "CE" or Path(src["path"]).name != "E0710C.csv"
            or gate.code_hash() != plan["code_sha256"]
            or batch.file_hash(src["path"]) != src["sha256"]
            or batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
        raise ValueError("D11 input, engine or exit rules changed")
    baseline = None
    for case in (gate.BASE, rules.C):
        checkpoint = review.checkpoint(REFERENCE, case, src["study_id"])
        data = review.read(checkpoint)
        gate.verify(data, gate.build_case(src["path"], case), src, plan,
                    checkpoint.parents[1] / "Workbooks", case, baseline)
        if case == gate.BASE:
            baseline = data
    return plan, src, cfg, baseline, data


def verify_repeats(data, source, reference):
    """Independently check original and retained blocks against the raw CSV and funnel."""
    times, prices = rules.quotes(source)
    decisions = {d["entry_decision_id"]: d for d in data["decisions"]}
    repeats = data["repeat_vetoes"]
    actual = {d["entry_decision_id"] for d in data["decisions"] if d["reason"] == REASON}
    if (not actual or len(actual) != len(repeats)
            or actual != {r["entry_decision_id"] for r in repeats}):
        raise ValueError("Retained veto evidence is missing or inconsistent")
    originals = {r["engine_tick"] for r in data["parent_decisions"]
                 if r["action"] == "avoid" and r["signal"] == rules.F}
    for r in repeats:
        d = decisions[r["entry_decision_id"]]
        start, end = r["original_tick"], r["engine_tick"]
        if (start not in originals or not 0 < start < end <= len(times)
                or d["entry_rule"] != rules.PARENT or d["engine_tick"] != end
                or d["allowed"] or d["executed"] or d["timestamp"] != r["timestamp"]
                or times[start-1] != rules.micros(datetime.fromisoformat(r["timestamp"]))
                or any(times[i] != times[start-1] or prices[i] != r["entry_price"]
                       for i in range(start-1, end))):
            raise ValueError("Retained veto differs from the source or the logged decision")
    first = repeats[0]["engine_tick"]
    def prefix(run):
        return [(d["engine_tick"], d["entry_rule"], d["reason"], d["executed"])
                for d in run["decisions"] if d["engine_tick"] < first]
    if prefix(reference) != prefix(data) or not any(
            e["entry_tick"] == first and e["entry_price"] == repeats[0]["entry_price"]
            for e in gate.parent_fills(reference)):
        raise ValueError("Unexpected first divergence from the saved F34C session")


def compare(src, before, after):
    def positions(data):
        n = src["study_id"]
        return gate.report.positions(data, n, dict(recording=n, record=src["record"], side=src["side"],
                                                  source_file=Path(src["path"]).name))
    old, new = positions(before), positions(after)
    left, right = map(f1.report.position_index, (old, new))
    pairs = f1.report.match(old, new, rules.C, CASE)
    for row in pairs:
        key = tuple(row[k] for k in ("recording","entry_tick","entry_rule","entry_price"))
        a, b = left.get(key, {}), right.get(key, {})
        for k in ("points","profitable_cts2","seconds_after_tp1"):
            row["before_"+k], row["after_"+k] = a.get(k), b.get(k)
        row["delta_points"] = b.get("points", 0) - a.get("points", 0)
    out = dict(before=gate.report.summary(old), after=gate.report.summary(new),
               removed=[r["entry_tick"] for r in pairs if r["status"] == "missing"],
               added=[r["entry_tick"] for r in pairs if r["status"] == "added"],
               preserved_slow_tp2=[r["entry_tick"] for r in pairs if r["slow_retained"]],
               lost_slow_tp2=[r["entry_tick"] for r in pairs if r["before_slow_tp2"] and not r["after_slow_tp2"]],
               lost_profitable_cts2=[r["entry_tick"] for r in pairs
                                     if r["before_profitable_cts2"] and not r["after_profitable_cts2"]])
    for k in ("points", "gross_points", "net_points", "fees", "net_pnl"):
        out["delta_"+k] = fsum(r["delta_"+k] for r in pairs)
    f1.require_equal(out["delta_net_pnl"], after["sessions"][0]["net_pnl"] -
                     before["sessions"][0]["net_pnl"], "Net comparison")
    return out, pairs


def main():
    plan, src, cfg, baseline, before = inputs()
    folder = OUTPUT / datetime.now().strftime(batch.RUN_TIMESTAMP)
    books = folder / "Workbooks"
    books.mkdir(parents=True)
    f1.setup_logging()
    print(f"Only D11 | {src['path']} | output {folder}", flush=True)
    run = batch.replay(cfg, src, plan["rules"], books, 0, before_session=install, after_session=collect)
    session, = run["sessions"]
    ticks = [e["entry_tick"] for e in run["entry_sizing"]]
    run["decisions"] = gate.e1.read_decisions(books / session["workbook"], run["entry_sizing"])
    if ticks != [e["entry_tick"] for e in run["entry_sizing"]]:
        raise ValueError("Entry ticks differ from the funnel")
    session.update(side=src["side"], study_id=src["study_id"], policy=CASE, file_apple_protection=True)
    session["evidence_sha256"] = review.checksum(run)
    batch.save_json(folder / "session.json", run)
    gate.verify(run, cfg, src, plan, books, CASE, baseline)
    verify_repeats(run, src, before)
    summary, pairs = compare(src, before, run)
    print(summary, flush=True)
    summary.update(reference=str(REFERENCE), reference_evidence=before["sessions"][0]["evidence_sha256"],
                   runner_sha256=batch.file_hash(__file__), repeat_vetoes=run["repeat_vetoes"])
    batch.save_json(folder / "summary.json", summary)
    with (folder / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(pairs[0]))
        writer.writeheader()
        writer.writerows(pairs)
    target = folder / "GateF34C_analysis.zip"
    with ZipFile(target.with_suffix(".tmp"), "w", ZIP_DEFLATED) as z:
        for name in ("summary.json", "comparison.csv", "session.json"):
            z.write(folder / name, name)
    target.with_suffix(".tmp").replace(target)
    print(target)


if __name__ == "__main__":
    main()
