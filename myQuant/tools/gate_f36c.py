"""Gate F3.6C. Sequential five-recording FILE_PAPER sizing study only.

Run python -B -m myQuant.tools.gate_f36c from AppleMango. The four targets
and control constrain replay coverage, never eligibility. F35-C owns vetoes,
risk capacity and initial promotion. Only a granted top-up can be withdrawn.
"""
from bisect import bisect_right
import csv
from datetime import datetime, timedelta
import gc
from io import StringIO
import json
from math import isfinite
from pathlib import Path
from zipfile import ZipFile

from myQuant.tools import gate_f35c as old
from myQuant.tools.gate_f35c import batch, f1, gate, policy, review, rules

CASE = "F36C"
OUTPUT = old.OUTPUT.parent / "GateF36C"
REFERENCE = old.OUTPUT / "20261220_180659_592004" / old.ARCHIVE
ARCHIVE_SHA = "4f61b023ae60e536465292910646b69bf44c071069c658339fca18ba9e2cd509"
TARGETS = {"E50": 11430, "E96": 6789, "E114": 18414, "E140": 6742}
CONTROL = {"E14": 12216}
PARAMS = dict(trend_seconds=180, recovery_seconds=60, momentum_max=50, ema_lookback=5)


def build_case(path):
    cfg = f1.config_to_json_dict(old.build_case(path, old.C))
    cfg["gate_f36c"] = dict(PARAMS)
    return rules.validate_and_freeze_config(cfg)


def classify(move180, move60, earlier, momentum, previous_gap, gap, spec=PARAMS):
    if not all(x is not None and isfinite(x) for x in
               (move180, move60, earlier, momentum, previous_gap, gap)):
        raise ValueError("Incomplete recovery evidence")
    incomplete = move180 < 0 < move60 and earlier > 0 and momentum <= spec["momentum_max"]
    fresh = previous_gap <= 0 < gap
    return dict(pre180=move180, pre60=move60, earlier=earlier, momentum=momentum,
                previous_gap=previous_gap, gap=gap, incomplete=incomplete, fresh=fresh,
                ordinary_only=incomplete and not fresh)


def measure(window, gaps, row, spec):
    # Price moves end on the prior raw quote. EMA snapshots and momentum
    # include the decision, with identical consecutive observations cached.
    def before(seconds):
        cutoff = window.last - timedelta(seconds=seconds)
        anchor = next((q for q in reversed(window.quotes) if q[0] <= cutoff),
                      window.quote_before_boundary)
        if anchor is None or anchor[0] > cutoff:
            raise ValueError("Missing pre-entry price anchor")
        return round(window.quotes[-2][1] - anchor[1], 8)
    return classify(before(spec["trend_seconds"]), before(spec["recovery_seconds"]),
                    row["earlier"], row["scores"][-1], gaps[-1-spec["ema_lookback"]], gaps[-1], spec)


def install(trader):
    cfg = trader.config
    if (cfg["run_profile"] != "FILE_PAPER" or cfg["gate_f35c"]["case"] != old.C
            or dict(cfg["gate_f36c"]) != PARAMS):
        raise ValueError("Expected protected F36C file study")
    strategy = trader.strategy
    ordinary, allocate = strategy._zones, strategy._size_new_entry
    trader.recoveries = []

    def allocate_after_f35(decision, timestamp, price):
        if (decision.allowed and decision.telemetry.get("matched_entry_rule_id") == old.PARENT
                and trader.position_manager.entries_opened_on(timestamp)):
            row = trader.reserve_rows[-1]
            if row["entry_decision_id"] != decision.telemetry["entry_decision_id"] or row["signal"]:
                raise ValueError("Misaligned reserve decision")
            m = measure(strategy._preentry_market_window, strategy._entry_tool_history["ema_gap"],
                        row, cfg["gate_f36c"])
            promoted = policy.promote(old.C, row)
            trader.recoveries.append(dict(m, engine_tick=row["engine_tick"], promoted=promoted,
                                          withdrawn=promoted and m["ordinary_only"]))
            if promoted and m["ordinary_only"]:
                strategy._zones = ordinary
        return allocate(decision, timestamp, price)

    # F35-C wraps this inner allocator and restores the original policy in
    # finally. Retain its file/dummy guards, first-trade handling and vetoes.
    strategy._size_new_entry = allocate_after_f35
    policy.install(trader)


def collect(trader, data):
    policy.collect(trader, data)
    data["recoveries"] = trader.recoveries


def read_rows(z, name):
    raw = z.read("Analysis/" + name + ".csv").decode("utf-8-sig")
    return [r for r in csv.DictReader(StringIO(raw)) if r["policy"] == old.C]


def scan(plan, parents):
    """Look up pre-entry evidence at archived fills. No engine replay here."""
    import pandas as pd
    out = {}
    for src in plan["sources"]:
        rec = src["record"]
        matches = [p for p in parents if p["record"] == rec]
        if not matches:
            continue
        if batch.file_hash(src["path"]) != src["sha256"]:
            raise ValueError(f"Changed source {rec}")
        times, prices = rules.quotes(src)
        price = pd.Series(prices)
        gaps = (price.ewm(span=12, adjust=False).mean() -
                price.ewm(span=28, adjust=False).mean()).tolist()
        for p in matches:
            tick = int(p["entry_tick"])
            j = tick - 1
            def at(sec):
                k = bisect_right(times, times[j]-sec*rules.SECOND, 0, j)-1
                if k < 0:
                    raise ValueError("Short reference history")
                return prices[k]
            snapshots = []
            k = j
            while len(snapshots) < 6:
                if k < 0:
                    raise ValueError("Missing EMA history")
                while k and (times[k], prices[k]) == (times[k-1], prices[k-1]):
                    k -= 1
                snapshots.append(gaps[k])
                k -= 1
            scores = rules.quality_path(times[:tick], prices[:tick])
            earlier = round(at(10)-at(30), 8)
            if (prices[j] != float(p["entry_price"]) or scores[-3:] != json.loads(p["scores"])
                    or earlier != float(p["earlier"])):
                raise ValueError(f"Archived input mismatch {rec}/{tick}")
            m = classify(round(prices[j-1]-at(180), 8), round(prices[j-1]-at(60), 8),
                         earlier, scores[-1], snapshots[-1], snapshots[0])
            promoted = p["top_up"] == "True"
            out[rec, tick] = dict(m, engine_tick=tick, promoted=promoted,
                                  withdrawn=promoted and m["ordinary_only"])
    return out


def inputs():
    if batch.file_hash(REFERENCE) != ARCHIVE_SHA:
        raise ValueError("F35-C archive changed")
    with ZipFile(REFERENCE) as z:
        plan = json.loads(z.read("plan.json"))
        parents = read_rows(z, "parent_positions")
    if (old.code_hash() != plan["code_sha256"] or
            batch.calculate_config_hash(old.build_case(plan["sources"][0]["path"], old.C))
            != plan["cases"][old.C]):
        raise ValueError("F35-C code or configuration changed")
    metrics = scan(plan, parents)
    if (len(metrics) != 93 or sum(r["promoted"] for r in metrics.values()) != 35
            or {k for k,r in metrics.items() if r["withdrawn"]} != set(TARGETS.items())
            or {k for k,r in metrics.items() if r["incomplete"] and r["fresh"]} != set(CONTROL.items())):
        raise ValueError("Unexpected F3.6B population, refusing to expand replay scope")
    return plan, metrics


def verify(data, cfg, src, plan, books, metrics):
    f1.verify(data, cfg, src, plan["rules"], books, CASE)
    rec = src["record"]
    expected = [v for (r,t),v in metrics.items() if r == rec]
    fills = gate.parent_fills(data)
    if len(fills) != len(expected) or len(data["recoveries"]) != len(expected):
        raise ValueError(f"Changed PARENT count in {rec}")
    for p, actual, ref in zip(fills, data["recoveries"], expected):
        for key, value in ref.items():
            f1.require_equal(actual[key], value, f"{rec} {key}")
        normal, funded = policy.capacity(p, cfg["risk"])
        promote = ref["promoted"] and not ref["withdrawn"]
        if (p["entry_tick"] != ref["engine_tick"] or p["zone"] != ("A" if promote else "B")
                or p["ordinary_lots"] != normal or p["final_lots"] != (funded if promote else normal)):
            raise ValueError(f"Unexpected PARENT allocation in {rec}")


def replay(src, plan, metrics, folder):
    cfg = build_case(src["path"])
    books = folder / "Workbooks"
    if (batch.file_hash(src["path"]) != src["sha256"] or
            batch.file_hash(f1.rules_path(cfg)) != plan["exit_csv_sha256"]):
        raise ValueError("Changed recording or exit rules")
    data = batch.replay(cfg, src, plan["rules"], books, 0, before_session=install, after_session=collect)
    s, = data["sessions"]
    ticks = [e["entry_tick"] for e in data["entry_sizing"]]
    data["decisions"] = gate.e1.read_decisions(books/s["workbook"], data["entry_sizing"])
    if ticks != [e["entry_tick"] for e in data["entry_sizing"]]:
        raise ValueError("Funnel entry tick mismatch")
    s.update(side=src["side"], study_id=src["study_id"], policy=CASE, file_apple_protection=True)
    s["evidence_sha256"] = review.checksum(data)
    verify(data, cfg, src, plan, books, metrics)
    batch.save_json(folder/(src["record"]+".json"), data)
    print(f"{src['record']} verified | {s['ticks']} ticks | {s['accepted_entries']} trades | "
          f"net {s['net_pnl']:.2f} | {s['elapsed_seconds']:.1f}s", flush=True)


def main():
    f1.setup_logging()
    plan, metrics = inputs()
    root = OUTPUT/datetime.now().strftime(batch.RUN_TIMESTAMP)
    (root/"Workbooks").mkdir(parents=True)
    print(root, flush=True)
    batch.save_json(root/"plan.json", dict(reference=str(REFERENCE), archive_sha256=ARCHIVE_SHA,
                    runner_sha256=batch.file_hash(__file__), parameters=PARAMS, targets=TARGETS,
                    control=CONTROL, case=CASE))
    for i, rec in enumerate({**TARGETS, **CONTROL}, 1):
        src, = [s for s in plan["sources"] if s["record"] == rec]
        print(f"[{i}/5] {rec} | {Path(src['path']).name}", flush=True)
        replay(src, plan, metrics, root)
        gc.collect()
    from myQuant.tools.gate_f36c_report import package
    package(root, plan, metrics)


if __name__ == "__main__":
    main()
