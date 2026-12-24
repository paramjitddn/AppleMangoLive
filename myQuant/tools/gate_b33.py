"""Gate B3.3. Replay independent NIFTY calls and puts through FILE_PAPER.

Run python -B -m myQuant.tools.gate_b33 with --check, no flags or --resume-latest.
Only the conditional arm can change an exit. The metrics run after settlement.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import math
from pathlib import Path
import re
from statistics import median

from myQuant.config.defaults import GATE_B33
from myQuant.tools import gate_b32 as batch

ANALYSIS_ZIP = "GateB33_analysis.zip"


def option_side(path):
    """Accept RA8 livePrice names and the older numeric dates ending in C or P."""
    stem = Path(path).stem.upper()
    match = re.fullmatch(r"(?:LIVEPRICE_)?NIFTY[A-Z0-9]+(CE|PE)(?:_\d+)*", stem)
    if match:
        return match[1]
    if re.fullmatch(r"\d{3,4}[CP]", stem):
        return stem[-1] + "E"
    raise ValueError(f"Cannot determine NIFTY CE or PE for {path}")


def build_case(path, percent, policy):
    study = dict(GATE_B33["thresholds"], side=option_side(path), policy=policy)
    return batch.build_case(path, percent, 0 if policy == "R0" else 1,
                            study=study, settings=GATE_B33)


def recording_side(path):
    side = option_side(path)
    with Path(path).open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.startswith("#"):
                break
            key, _, value = line[1:].partition("=")
            if key.strip().lower() == "symbol" and option_side(value.strip()) != side:
                raise ValueError(f"Contract side conflicts with filename for {path}")
    return side


def plan(archive, input_dir):
    manifest = batch.plan(archive, input_dir, matrix=GATE_B33["cases"], make_case=build_case)
    manifest.update(study="B3.3", thresholds=GATE_B33["thresholds"])
    for src in manifest["sources"]:
        src["side"] = recording_side(src["path"])
    counts = Counter(s["side"] for s in manifest["sources"])
    print(f"Independent recordings: CE {counts['CE']}, PE {counts['PE']}. {GATE_B33['thresholds']}")
    return manifest


def expected_distance(study, row):
    # Verify control and conditional decisions from the sale, including the
    # exact 15-second and one-point boundaries. No target inferred from LTP.
    elapsed = (datetime.fromisoformat(row["tp1_time"]) -
               datetime.fromisoformat(row["entry_time"])).total_seconds()
    eligible = (elapsed > study["ce_after_seconds"] if study["side"] == "CE"
                else row["dip_before_tp1"] >= study["pe_dip_points"])
    if (row["side"] != study["side"] or row["policy"] != study["policy"]
            or elapsed != row["seconds_to_tp1"] or eligible != row["qualifies_r1"]):
        raise ValueError(f"Inconsistent TP1 evidence for {row['position_id']}")
    policy = study["policy"]
    if study.get("study_id") == "B3.5A":
        # This flag is independently derived by Entry Sizing from all accepted
        # entries, including a first trade that closed without ever hitting TP1.
        if type(row.get("first_trade")) is not bool:
            raise ValueError("Missing first-trade evidence")
        if policy == "first_r0" and row["first_trade"]:
            return 0
        if policy == "conditional_075":
            return 0.75 if eligible else 0
    return int(policy == "R1" or (policy in ("conditional", "first_r0") and eligible))


def outcome_group(final_reason, remaining, ticks, seconds, fast_seconds):
    if not remaining:
        return "flat_at_tp1"
    if final_reason == "Take Profit 2":
        if ticks == 0:
            return "same_tick"
        return "fast_tp2" if seconds <= fast_seconds else "slow_tp2"
    if final_reason in ("Engine Loop Ended Finalizer", "Session End"):
        return "cut_short"
    return "no_tp2"


def path_metrics(times, prices, a, b, c, tp_points):
    """Zero-based entry, TP1 and final fill indices in original CSV order.

    No tick later than b contributes to a decision metric, even if several
    rows share a timestamp. Post-sale checkpoints are for analysis only.
    """
    def move(n):
        return round(prices[b] - prices[b-n], 8) if b >= n else None

    def gap(lo, hi):
        return max(((times[i] - times[i-1]).total_seconds() for i in range(lo+1, hi+1)), default=0.)

    gain = prices[b] - prices[a]
    path = sum(abs(prices[i] - prices[i-1]) for i in range(a+1, b+1))
    r = dict(ticks_to_tp1=b-a, gain_at_tp1=round(gain, 8),
             overshoot=round(gain-tp_points[0], 8), distance_to_tp2=round(tp_points[1]-gain, 8),
             crossing_move=move(1), move_5_ticks=move(5), move_10_ticks=move(10),
             path_efficiency=round(gain/path, 6) if path else None,
             mean_abs_move_10_ticks=(round(sum(abs(prices[i]-prices[i-1])
                                             for i in range(b-9, b+1))/10, 8) if b >= 10 else None),
             gap_to_tp1_s=gap(a, b), gap_after_tp1_s=gap(b, c))
    for seconds in (5, 10):
        # Only a prior tick at or before the lookback boundary can be used.
        start = times[b] - timedelta(seconds=seconds)
        j = next((i for i in range(b-1, -1, -1) if times[i] <= start), None)
        r[f"move_{seconds}s"] = move(b-j) if j is not None else None
        r[f"lookback_{seconds}s_actual"] = (times[b]-times[j]).total_seconds() if j is not None else None
    for seconds in (1, 3, 5, 10):
        # A fill on the checkpoint tick is already closed.
        end = times[b] + timedelta(seconds=seconds)
        j = next((i for i in range(b+1, c) if times[i] >= end), None)
        r[f"post_{seconds}s_points"] = round(prices[j]-prices[a], 8) if j is not None else None
        r[f"post_{seconds}s_actual"] = (times[j]-times[b]).total_seconds() if j is not None else None
    return r


def analyze(cfg, data, sim):
    """Offline only. Read the simulator's normalized tape once after export."""
    study = cfg["gate_b33"]
    session, = data["sessions"]
    if any(session[k] != v for k, v in study.items()):
        raise ValueError("Frozen TP1 policy does not match workbook")
    if sim.detected_symbol and option_side(sim.detected_symbol) != study["side"]:
        raise ValueError("Recorded contract differs from frozen option side")
    outcomes = data["tp1_outcomes"] = []
    paths = data["tp1_paths"] = []
    if not data["tp1_ratchet"]:
        return
    legs = defaultdict(list)
    for leg in data["exit_legs"]:
        legs[leg["position_id"]].append(leg)
    for row in data["tp1_ratchet"]:
        pid = row["position_id"]
        final = legs[pid][-1]
        a, b, c = (row[k]-1 for k in ("entry_tick", "tp1_tick", "exit_tick"))
        if not 0 <= a <= b <= c < sim.index:
            raise ValueError(f"Invalid tick sequence for {pid}")
        # Include a short pre-entry lead-in for the tick-based features, plus
        # enough history to cover a ten-second lookback in a busy recording.
        start = max(0, a-10)
        stamp = sim.data["timestamp"]
        while start and stamp.iloc[start] > stamp.iloc[b] - timedelta(seconds=10):
            start -= 1
        times = [v.to_pydatetime() if hasattr(v, "to_pydatetime") else v
                 for v in stamp.iloc[start:c+1]]
        prices = sim.data["price"].iloc[start:c+1].tolist()
        a, b, c = a-start, b-start, c-start
        for j, at, price in ((a, row["entry_time"], row["entry_price"]),
                             (b, row["tp1_time"], row["tp1_price"]),
                             (c, final["exit_time"], final["exit_price"])):
            if times[j] != datetime.fromisoformat(at) or not math.isclose(prices[j], price):
                raise ValueError(f"Fill does not match source tick {j+start+1} for {pid}")
        seconds = (times[c]-times[b]).total_seconds()
        group = outcome_group(final["exit_reason"], row["remaining_quantity"], c-b,
                              seconds, study["fast_tp2_seconds"])
        features = path_metrics(times, prices, a, b, c, cfg["risk"]["tp_points"])
        outcomes.append(dict(**row, **features, outcome=group, final_reason=final["exit_reason"],
                             final_price=final["exit_price"], final_time=final["exit_time"],
                             ticks_after_tp1=c-b, seconds_after_tp1=seconds,
                             tp2_seconds=seconds if final["exit_reason"] == "Take Profit 2" else None,
                             position_net=sum(x["net_pnl"] for x in legs[pid]),
                             position_fees=sum(x["fees"] for x in legs[pid])))
        for j in range(len(times)):
            paths.append(dict(side=study["side"], position_id=pid, tick=j+start+1,
                              time=times[j].isoformat(), seconds_from_tp1=(times[j]-times[b]).total_seconds(),
                              price=prices[j], points_from_entry=round(prices[j]-prices[a], 8),
                              entry=j == a, tp1=j == b, final_exit=j == c))


def replay(cfg, source, rules, folder, policy):
    study = cfg["gate_b33"]
    if study["side"] != source["side"] or study["policy"] != policy:
        raise ValueError("Frozen case differs from planned bot or policy")
    return batch.replay(cfg, source, rules, folder, lambda row: expected_distance(study, row), analyze=analyze)


def summaries(tables):
    groups = defaultdict(list)
    for row in tables["tp1_outcomes"]:
        groups[row["side"], row["outcome"]].append(row)
    fields = ("seconds_to_tp1", "dip_before_tp1", "momentum_entry", "momentum_tp1",
              "atr_entry", "atr_tp1",
              "overshoot", "crossing_move", "move_5_ticks", "move_10_ticks", "move_5s",
              "move_10s", "path_efficiency", "mean_abs_move_10_ticks", "seconds_after_tp1")
    result = []
    for (side, outcome), rows in sorted(groups.items()):
        item = dict(side=side, policy=rows[0]["policy"], outcome=outcome, positions=len(rows),
                    negative=sum(r["position_net"] < 0 for r in rows),
                    net=sum(r["position_net"] for r in rows),
                    gap_over_5s=sum(max(r["gap_to_tp1_s"], r["gap_after_tp1_s"]) > 5 for r in rows))
        for key in fields:
            values = [r[key] for r in rows if r[key] is not None]
            item["median_" + key] = median(values) if values else None
        result.append(item)
    bots = []
    for side in ("CE", "PE"):
        sessions = [r for r in tables["sessions"] if r["side"] == side]
        if not sessions:
            continue
        positions = defaultdict(float)
        for leg in tables["exit_legs"]:
            if leg["side"] == side:
                positions[leg["recording"], leg["position_id"]] += leg["net_pnl"]
        bots.append(dict(side=side, policy=sessions[0]["policy"], recordings=len(sessions),
                         positions=len(positions), losses=sum(n < 0 for n in positions.values()),
                         negative_total=sum(n for n in positions.values() if n < 0),
                         tp1=sum(r["committed_tp1"] for r in sessions),
                         tp2=sum(r["tp2"] for r in sessions),
                         net=sum(positions.values()), worst_session=min(r["net_pnl"] for r in sessions)))
    return {"bot_summary": bots, "tp1_groups": result}


def package(root, manifest):
    batch.summarize(root, manifest, archive_name=ANALYSIS_ZIP,
                    extra_tables=("tp1_outcomes", "tp1_paths"), summary_rows=summaries)


def main():
    batch.run_batch(GATE_B33, "Gate B3.3", __doc__, ANALYSIS_ZIP,
                    plan, build_case, replay, package)


if __name__ == "__main__":
    main()
