"""Read only the reviewed Astra R0 evidence. No strategy or later fills are simulated here."""
from bisect import bisect_left
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from openpyxl import load_workbook

from myQuant.core.preentry_market_window import PreentryMarketWindow
from myQuant.tools import gate_apple_rules as rules, gate_c21 as review
from myQuant.tools.gate_b35b import read_tape, require
from myQuant.utils.config_helper import config_to_json_dict

# Pin both sides. The C1.3 workbooks predate the two writer-only rows.
# Never claim that an archived workbook emitted a Gate C warning.
ARCHIVE_RULES = {
    "entry": "f3dbfa57a085687b7f1d9caa8e5de14d7aba65859286c7af0412727b312be6d1",
    "avoid": "3a7312036ddf9795e078deb9c5905ca2fd6c53579d66aa9ba9083108583b57bd",
}
CURRENT_RULES = dict(ARCHIVE_RULES, avoid="91c042bcf7870f9b292d786f16ee04e046817ed852a65df4d095233711ee80f5")
PLAN = review.SETTINGS["output"] / "20261215_170926_470144" / "plan.json"
PLAN_SHA = "af4455970c0c268b9800cf70b2f0f3372995a61a4a09d6c299ad54c75fdf262a"
ENGINE_SHA = "8857d6ef89ca7ade5feb896f158dde6459cd2a047b11322b54adcbcafb3eb8f1"


def references(hashes):
    try:
        if review.code_hash() != ENGINE_SHA or review.batch.file_hash(PLAN) != PLAN_SHA:
            raise ValueError("unverified reference or engine")
        plan = review.read(PLAN)
        require(hashes == CURRENT_RULES and plan["rules"] == ARCHIVE_RULES, "reference rule mismatch")
        return {s["sha256"]: s for s in plan["sources"] if s["cohort"] == "Astra"}
    except (ValueError, OSError) as exc:
        print(f"Archive unavailable ({exc}). Using fresh replays.", flush=True)
        return {}


def trading_config(cfg):
    result = config_to_json_dict(cfg)
    result.pop("gate_b32_case")
    sizing = result["gate_c13"]
    result["gate_c13"] = {k: sizing[k] for k in ("side", "reserve_points", "fast_tp2_seconds")}
    return result


def baseline(src, ref, cfg, hashes):
    require(all(src[k] == ref[k] for k in ("path", "sha256", "side", "cohort")), "reference mismatch")
    original = review.build_case(Path(src["path"]), "R0")
    require(trading_config(original) == trading_config(cfg), "different baseline settings")
    require(hashes == CURRENT_RULES, "unreviewed APPLE rules")
    # Reconstruct only the historical schema for exact hash verification.
    # Never alter either frozen run config or any saved evidence.
    historical = config_to_json_dict(original)
    historical["empirical_entry_permission"].pop("apple_observation")
    data = review.baseline(ref, ARCHIVE_RULES, historical)
    book = Path(ref["baseline"]).parents[1] / "Workbooks" / data["sessions"][0]["workbook"]
    return data, book


def decision_inputs(book, entries):
    # Reconcile all permissions, including ones that might have had no fill.
    # A missing decision must never count as a negative rule match.
    allowed, inputs = {}, {}
    count, expected = 0, None
    wb = load_workbook(book, read_only=True, data_only=True, keep_links=False)
    try:
        for sheet in wb:
            if sheet.title != "SessionLog" and not sheet.title.startswith("SessionLog "):
                continue
            for cells in sheet.values:
                text = "".join(str(v) for v in cells if v is not None)
                if "[ENTRY_DIAGNOSTICS_SUMMARY]" in text:
                    match = re.search(r"complete=True \| candidates=(\d+)", text)
                    require(expected is None and match, "invalid diagnostics summary")
                    expected = int(match[1])
                elif "[EPE_RULE_FUNNEL] " in text:
                    count += 1
                    if '"permission_allowed":false' in text:
                        continue
                    event = json.loads(text.split("[EPE_RULE_FUNNEL] ", 1)[1])
                    require(event["permission_allowed"] is True, "unknown permission")
                    if event["selected_rule_id"] == rules.APPLE:
                        key = event["entry_decision_id"]
                        require(key and key not in allowed, "duplicate APPLE permission")
                        allowed[key] = event["engine_tick"]
                elif "[ENTRY_ANALYSIS] " in text:
                    meta = json.loads(text.split("[ENTRY_ANALYSIS] ", 1)[1])["decision_telemetry"]
                    if meta["matched_entry_rule_id"] == rules.APPLE:
                        key = meta["entry_decision_id"]
                        require(key and key not in inputs, "duplicate APPLE analysis")
                        inputs[key] = meta
    finally:
        wb.close()
    ticks = {e["entry_decision_id"]: e["entry_tick"] for e in entries}
    require(count == expected and len(ticks) == len(entries) and allowed == ticks
            and inputs.keys() == ticks.keys(), "incomplete APPLE decisions")
    return inputs


def screen(data, book, path, spec):
    entries = [e for e in data["entry_sizing"] if e["entry_rule"] == rules.APPLE]
    features = decision_inputs(book, entries)
    rows = []
    if not entries:
        return rows
    times, prices, _ = read_tape(path, data["sessions"][0])
    for entry in entries:
        key, tick = entry["entry_decision_id"], entry["entry_tick"]
        meta = features[key]
        require(0 < tick <= len(times) and times[tick-1] == datetime.fromisoformat(entry["entry_time"])
                and prices[tick-1] == entry["entry_price"], "unaligned APPLE entry")
        require(all(k in meta for k in ("green_ticks", "momentum_delta_last3",
                                        "entry_ema_gap_signed", "signed_drift_fraction_30s")),
                "missing APPLE feature")
        # Include the quote across the left edge. End at this ordinal, even
        # when later quotes carry the same timestamp. Indicators come from
        # the original decision, only prices and timing are read from the tape.
        start = max(0, bisect_left(times, times[tick-1]-timedelta(seconds=180), 0, tick)-1)
        window = PreentryMarketWindow()
        for i in range(start, tick):
            if i and abs(prices[i]-prices[i-1]) > .30*prices[i-1]:
                raise ValueError("uncertain quote acceptance")
            window.update(times[i], prices[i], 1., 1.)
        values = rules.measure(window, tick, meta, spec)
        rows.append(dict(entry_decision_id=key, engine_tick=tick, decision_time=entry["entry_time"],
                         decision_price=entry["entry_price"], entry_rule=rules.APPLE,
                         original_lots=meta["approved_lots"], **values, executed=True,
                         position_id=entry["position_id"]))
    return rows
