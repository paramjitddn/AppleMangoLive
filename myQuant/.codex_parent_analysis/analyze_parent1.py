from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import load_workbook


FOLDER = Path(os.environ.get(
    "PARENT_ANALYSIS_FOLDER",
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\Parent1",
))
OUT_DIR = Path(os.environ.get(
    "PARENT_ANALYSIS_OUT_DIR",
    str(Path(__file__).resolve().parent / "parent1_analysis"),
))
OUT_DIR.mkdir(parents=True, exist_ok=True)


def json_after_marker(line: str, marker: str):
    try:
        return json.loads(line.split(marker, 1)[1])
    except Exception:
        return None


def as_num(value):
    if value is None or value == "":
        return np.nan
    try:
        return float(value)
    except Exception:
        return np.nan


def safe_pf(win: float, loss: float):
    if loss < 0:
        return win / abs(loss)
    return np.inf if win > 0 else np.nan


all_legs: list[dict] = []
all_entries: list[dict] = []
file_rows: list[dict] = []
rule_hashes = Counter()
avoid_hashes = Counter()
config_hashes = Counter()
compatibility = Counter()
funnel_unique: dict[str, dict] = {}
block_unique: set[str] = set()
parse_errors = Counter()

files = sorted(FOLDER.glob("*.xlsx"))
for file_index, path in enumerate(files, start=1):
    wb = load_workbook(path, read_only=True, data_only=True)

    # Rule/config snapshot.
    rule_ws = wb["Rules"]
    rule_values = [row[0].value for row in rule_ws.iter_rows(min_col=1, max_col=1)]
    rule_second = [row[0].value for row in rule_ws.iter_rows(min_col=2, max_col=2)]
    rule_map = dict(zip(rule_values, rule_second))
    if rule_map.get("EntryRules SHA-256"):
        rule_hashes[str(rule_map["EntryRules SHA-256"])] += 1
    if rule_map.get("AvoidRules SHA-256"):
        avoid_hashes[str(rule_map["AvoidRules SHA-256"])] += 1
    if rule_map.get("Configuration hash"):
        config_hashes[str(rule_map["Configuration hash"])] += 1
    compatibility[str(rule_map.get("Rule compatibility"))] += 1

    # Trade legs.
    ws = wb["Forward Test Results"]
    header = None
    header_row = None
    for row_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
        vals = list(row)
        if "Trade ID" in vals and "Position ID" in vals:
            header = vals
            header_row = row_idx
            break
    if header is None:
        parse_errors["missing_trade_header"] += 1
        wb.close()
        continue
    for row in ws.iter_rows(min_row=header_row + 1, values_only=True):
        values = list(row)
        record = {str(k): v for k, v in zip(header, values) if k is not None}
        if not record.get("Position ID"):
            continue
        record["source_file"] = path.name
        record["source_index"] = file_index
        all_legs.append(record)

    # Accepted entry telemetry and funnel counts.
    log_ws = wb["Logs"]
    file_entry_count = 0
    file_funnel_count = 0
    file_block_count = 0
    for (value,) in log_ws.iter_rows(min_col=1, max_col=1, values_only=True):
        if not isinstance(value, str):
            continue
        if "[ENTRY_ANALYSIS] " in value:
            payload = json_after_marker(value, "[ENTRY_ANALYSIS] ")
            if payload:
                decision = payload.get("decision_telemetry", {}) or {}
                analysis = payload.get("analysis_telemetry", {}) or {}
                execution = payload.get("execution_telemetry", {}) or {}
                rec = {
                    "source_file": path.name,
                    "timestamp": payload.get("timestamp"),
                    **{f"d_{k}": v for k, v in decision.items() if not isinstance(v, (dict, list))},
                    **{f"a_{k}": v for k, v in analysis.items() if not isinstance(v, (dict, list))},
                    **{f"x_{k}": v for k, v in execution.items() if not isinstance(v, (dict, list))},
                }
                all_entries.append(rec)
                file_entry_count += 1
            else:
                parse_errors["entry_analysis_json"] += 1
        elif "[EPE_RULE_FUNNEL] " in value:
            payload = json_after_marker(value, "[EPE_RULE_FUNNEL] ")
            if payload and payload.get("entry_decision_id"):
                key = f"{path.name}|{payload['entry_decision_id']}"
                funnel_unique[key] = payload
                file_funnel_count += 1
        elif "[AVOID_RULE_BLOCK] " in value:
            payload = json_after_marker(value, "[AVOID_RULE_BLOCK] ")
            if payload and payload.get("entry_decision_id"):
                block_unique.add(f"{path.name}|{payload['entry_decision_id']}")
                file_block_count += 1

    file_rows.append({
        "source_file": path.name,
        "entry_analysis_count": file_entry_count,
        "funnel_lines": file_funnel_count,
        "block_lines": file_block_count,
    })
    wb.close()

legs = pd.DataFrame(all_legs)
entries = pd.DataFrame(all_entries)
file_df = pd.DataFrame(file_rows)

for col in ["Entry Time", "Exit Time"]:
    legs[col] = pd.to_datetime(legs[col], errors="coerce")
for col in ["Entry Price", "Exit Price", "Qty", "Gross PnL", "Commission", "Net PnL", "Duration (min)"]:
    legs[col] = pd.to_numeric(legs[col], errors="coerce")

entry_num_cols = [
    "d_entry_atr_slope", "d_entry_ema_gap_signed", "d_seconds_since_last_entry",
    "d_entry_atr", "d_adverse_recent_velocity", "d_adverse_per_minute_last10",
    "d_adverse_points_recent_high", "d_adverse_points_session_high", "d_green_ticks",
    "d_momentum_delta_last3", "d_ema_gap_slope_points", "d_entry_time_seconds",
    "d_requested_lots", "d_approved_lots", "d_base_lots", "d_final_scalar",
    "a_atr_delta_last3", "a_atr_delta_last5", "a_atr_pct_change_last3",
    "a_ema_fast_slope_points", "a_ema_slow_slope_points", "a_ema_gap_delta_last3",
    "a_ema_gap_delta_last5", "a_momentum_quality", "a_momentum_slope_last3",
    "x_executed_qty",
]
for col in entry_num_cols:
    if col in entries:
        entries[col] = pd.to_numeric(entries[col], errors="coerce")


def classify_path(reasons: list[str]):
    reasons = [str(v) for v in reasons]
    has_tp1 = "Take Profit 1" in reasons
    has_tp2 = "Take Profit 2" in reasons
    has_bsl = "Base SL" in reasons
    if has_tp1 and has_tp2:
        return "TP1→TP2"
    if has_tp1 and has_bsl:
        return "TP1→BSL"
    if has_tp1 and "CTS2" in reasons:
        return "TP1→CTS2"
    if has_tp1 and "Session End" in reasons:
        return "TP1→Session End"
    if has_bsl:
        return "Standalone BSL"
    if "CTS1-H" in reasons:
        return "CTS1-H"
    if "CTS1" in reasons:
        return "CTS1"
    if "Session End" in reasons:
        return "Session End"
    return " + ".join(reasons)


position_rows = []
for (source_file, position_id), group in legs.groupby(["source_file", "Position ID"], sort=False):
    group = group.sort_values(["Exit Time", "Trade ID"])
    qty = float(group["Qty"].sum())
    gross = float(group["Gross PnL"].sum())
    commission = float(group["Commission"].sum())
    net = float(group["Net PnL"].sum())
    reasons = group["Exit Reason"].astype(str).tolist()
    entry_time = group["Entry Time"].iloc[0]
    position_rows.append({
        "source_file": source_file,
        "position_id": str(position_id),
        "entry_decision_id": str(group["Entry Decision ID"].iloc[0]),
        "entry_time": entry_time,
        "exit_time": group["Exit Time"].max(),
        "entry_price": float(group["Entry Price"].iloc[0]),
        "entry_qty": qty,
        "lots": qty / 65.0,
        "gross_pnl": gross,
        "commission": commission,
        "net_pnl": net,
        "gross_points": gross / qty if qty else np.nan,
        "net_points": net / qty if qty else np.nan,
        "exit_legs": len(group),
        "exit_path": classify_path(reasons),
        "has_tp1": "Take Profit 1" in reasons,
        "has_tp2": "Take Profit 2" in reasons,
        "has_bsl": "Base SL" in reasons,
        "standalone_bsl": ("Base SL" in reasons and "Take Profit 1" not in reasons),
        "large_loss": (gross / qty <= -5.0) if qty else False,
        "date": entry_time.date() if not pd.isna(entry_time) else None,
        "month": entry_time.strftime("%Y-%m") if not pd.isna(entry_time) else None,
        "side": "C" if re.search(r"(?:^|\d)C(?:-|\s)", source_file, re.I) else ("P" if re.search(r"(?:^|\d)P(?:-|\s)", source_file, re.I) else "?"),
    })
positions = pd.DataFrame(position_rows)

# Exact join is position-id based; fall back to entry decision ID for diagnostics only.
if not entries.empty:
    entries["position_id"] = entries["x_position_id"].astype(str)
    entries = entries.sort_values("timestamp").drop_duplicates(["source_file", "position_id"], keep="last")
    positions = positions.merge(entries, on=["source_file", "position_id"], how="left", validate="one_to_one")


def summary_frame(df: pd.DataFrame):
    pos_win = df.loc[df.gross_points > 0, "gross_points"].sum()
    pos_loss = df.loc[df.gross_points < 0, "gross_points"].sum()
    pnl_win = df.loc[df.gross_pnl > 0, "gross_pnl"].sum()
    pnl_loss = df.loc[df.gross_pnl < 0, "gross_pnl"].sum()
    return {
        "positions": int(len(df)),
        "exit_legs": int(df.exit_legs.sum()),
        "gross_pnl": float(df.gross_pnl.sum()),
        "commission": float(df.commission.sum()),
        "net_pnl": float(df.net_pnl.sum()),
        "gross_points_sum": float(df.gross_points.sum()),
        "gross_winner_points": float(pos_win),
        "gross_loss_points": float(pos_loss),
        "point_pf": float(safe_pf(pos_win, pos_loss)),
        "gross_profit_currency": float(pnl_win),
        "gross_loss_currency": float(pnl_loss),
        "currency_pf": float(safe_pf(pnl_win, pnl_loss)),
        "win_rate_gross": float((df.gross_points > 0).mean()),
        "large_loss_n": int(df.large_loss.sum()),
        "large_loss_pct": float(df.large_loss.mean()),
        "standalone_bsl_n": int(df.standalone_bsl.sum()),
        "standalone_bsl_pct": float(df.standalone_bsl.mean()),
        "mean_gross_points": float(df.gross_points.mean()),
        "median_gross_points": float(df.gross_points.median()),
    }


overall = summary_frame(positions)

monthly = []
for month, group in positions.groupby("month", dropna=False):
    monthly.append({"month": month, **summary_frame(group)})
monthly_df = pd.DataFrame(monthly)

daily = []
for date, group in positions.groupby("date", dropna=False):
    daily.append({"date": str(date), **summary_frame(group)})
daily_df = pd.DataFrame(daily).sort_values("date")

file_summaries = []
for source_file, group in positions.groupby("source_file", dropna=False):
    file_summaries.append({"source_file": source_file, **summary_frame(group)})
file_summary_df = pd.DataFrame(file_summaries).sort_values("net_pnl")

path_summaries = []
for path_name, group in positions.groupby("exit_path", dropna=False):
    path_summaries.append({"exit_path": path_name, **summary_frame(group)})
path_df = pd.DataFrame(path_summaries).sort_values("gross_pnl")

lot_summaries = []
for lots, group in positions.groupby("lots", dropna=False):
    lot_summaries.append({"lots": lots, **summary_frame(group)})
lot_df = pd.DataFrame(lot_summaries).sort_values("lots")

first_summaries = []
if "d_is_first_entry" in positions:
    for first, group in positions.groupby("d_is_first_entry", dropna=False):
        first_summaries.append({"is_first_entry": first, **summary_frame(group)})
    first_df = pd.DataFrame(first_summaries)
else:
    first_df = pd.DataFrame()

# Binned views use explicit, stable boundaries.
bin_specs = {
    "d_entry_ema_gap_signed": ([-np.inf, .15, .225, .30, .375, .45, .525, np.inf], None),
    "d_adverse_points_recent_high": ([-np.inf, 3, 5, 7, 9, 11, 13, np.inf], None),
    "d_entry_atr_slope": ([-np.inf, -.05, -.03, -.01, 0, .01, .03, .05, np.inf], None),
    "d_entry_atr": ([-np.inf, .3, .5, .7, 1.0, 1.5, np.inf], None),
    "d_adverse_recent_velocity": ([-np.inf, -100, -80, -60, -40, -20, 0, 20, np.inf], None),
    "d_adverse_per_minute_last10": ([-np.inf, -80, -60, -40, -20, 0, 20, 40, np.inf], None),
    "d_adverse_points_session_high": ([-np.inf, 3, 10, 20, 40, 80, np.inf], None),
    "d_momentum_delta_last3": ([-np.inf, -40, -20, 0, 20, 40, np.inf], None),
    "d_ema_gap_slope_points": ([-np.inf, -.05, -.03, -.01, 0, .01, .03, .05, .10, np.inf], None),
    "d_green_ticks": ([-np.inf, 3.5, 4.5, 5.5, 6.5, 8.5, np.inf], None),
    "d_seconds_since_last_entry": ([-np.inf, 20, 70, 120, 300, 600, np.inf], None),
    "d_entry_time_seconds": ([0, 9.5*3600, 10.5*3600, 11.5*3600, 12.5*3600, 13.5*3600, 14.5*3600, 15.5*3600], None),
    "a_atr_delta_last3": ([-np.inf, -.1, -.05, -.02, 0, .02, .05, .1, np.inf], None),
    "a_ema_gap_delta_last3": ([-np.inf, -.2, -.1, -.05, 0, .05, .1, .2, np.inf], None),
    "a_momentum_quality": ([-np.inf, 30, 40, 50, 60, 70, 80, np.inf], None),
}

bin_rows = []
for metric, (bins, labels) in bin_specs.items():
    if metric not in positions:
        continue
    cut = pd.cut(positions[metric], bins=bins, labels=labels, right=False, include_lowest=True)
    for interval, group in positions.groupby(cut, observed=True):
        bin_rows.append({"metric": metric, "slice": str(interval), **summary_frame(group)})
metric_bins_df = pd.DataFrame(bin_rows)

# Candidate contiguous one-sided avoids. These are descriptive on the Parent1 replay, not projections.
avoid_metrics = [
    "d_entry_ema_gap_signed", "d_adverse_points_recent_high", "d_entry_atr_slope", "d_entry_atr",
    "d_adverse_recent_velocity", "d_adverse_per_minute_last10", "d_adverse_points_session_high",
    "d_momentum_delta_last3", "d_ema_gap_slope_points", "d_green_ticks", "d_seconds_since_last_entry",
    "d_entry_time_seconds", "a_atr_delta_last3", "a_ema_gap_delta_last3", "a_momentum_quality",
]

candidate_rows = []
base = overall
for metric in avoid_metrics:
    if metric not in positions:
        continue
    series = positions[metric]
    non_null = series.dropna()
    if non_null.nunique() < 3:
        continue
    quantiles = sorted(set(float(v) for v in non_null.quantile([.1,.2,.3,.4,.5,.6,.7,.8,.9]).values if np.isfinite(v)))
    for threshold in quantiles:
        for direction in ("LT", "GE"):
            mask = (series < threshold) if direction == "LT" else (series >= threshold)
            removed = positions.loc[mask.fillna(False)]
            kept = positions.loc[~mask.fillna(False)]
            if len(removed) < 30 or len(kept) < 300:
                continue
            rem = summary_frame(removed)
            keep = summary_frame(kept)
            month_vals = removed.groupby("month").gross_pnl.sum().to_dict()
            candidate_rows.append({
                "metric": metric,
                "direction": direction,
                "threshold": threshold,
                "removed_n": rem["positions"],
                "removed_pct": rem["positions"] / base["positions"],
                "removed_gross_pnl": rem["gross_pnl"],
                "removed_net_pnl": rem["net_pnl"],
                "removed_loss_currency": rem["gross_loss_currency"],
                "removed_profit_currency": rem["gross_profit_currency"],
                "removed_large_loss_n": rem["large_loss_n"],
                "removed_standalone_bsl_n": rem["standalone_bsl_n"],
                "kept_n": keep["positions"],
                "kept_gross_pnl": keep["gross_pnl"],
                "kept_net_pnl": keep["net_pnl"],
                "kept_currency_pf": keep["currency_pf"],
                "kept_large_loss_pct": keep["large_loss_pct"],
                "kept_standalone_bsl_pct": keep["standalone_bsl_pct"],
                "month_removed_pnl": json.dumps(month_vals, sort_keys=True),
                "negative_months": int(sum(v < 0 for v in month_vals.values())),
            })
candidate_df = pd.DataFrame(candidate_rows)
if not candidate_df.empty:
    candidate_df["descriptive_gross_improvement"] = -candidate_df["removed_gross_pnl"]
    candidate_df["loss_to_profit_removed"] = abs(candidate_df["removed_loss_currency"]) / candidate_df["removed_profit_currency"].replace(0, np.nan)
    candidate_df = candidate_df.sort_values(
        ["negative_months", "descriptive_gross_improvement", "removed_large_loss_n"],
        ascending=[False, False, False],
    )

# Funnel diagnostic.
funnel_records = list(funnel_unique.values())
funnel_matched = sum(bool(rec.get("matched_rule_ids")) for rec in funnel_records)
failed_stage = Counter()
for rec in funnel_records:
    rules = rec.get("rules") or []
    if rules and not rules[0].get("matched"):
        failed_stage[str(rules[0].get("first_failed_stage"))] += 1

metadata = {
    "files": len(files),
    "rule_hashes": dict(rule_hashes),
    "avoid_hashes": dict(avoid_hashes),
    "config_hash_count": len(config_hashes),
    "config_hashes": dict(config_hashes),
    "compatibility": dict(compatibility),
    "trade_legs": int(len(legs)),
    "positions": int(len(positions)),
    "entry_analysis_rows": int(len(entries)),
    "positions_with_entry_analysis": int(positions["d_entry_decision_id"].notna().sum()) if "d_entry_decision_id" in positions else 0,
    "funnel_unique_decisions": len(funnel_records),
    "funnel_matched_decisions": funnel_matched,
    "blocked_unique_decisions": len(block_unique),
    "failed_stage": dict(failed_stage),
    "parse_errors": dict(parse_errors),
    "date_min": str(positions.entry_time.min()),
    "date_max": str(positions.entry_time.max()),
    "entry_ema_min": float(positions.d_entry_ema_gap_signed.min()),
    "entry_ema_max": float(positions.d_entry_ema_gap_signed.max()),
    "entry_recent_min": float(positions.d_adverse_points_recent_high.min()),
    "entry_recent_max": float(positions.d_adverse_points_recent_high.max()),
    "entry_rule_ema_violations": int((~positions.d_entry_ema_gap_signed.between(.15, .525, inclusive="left")).sum()),
    "entry_rule_recent_violations": int((~positions.d_adverse_points_recent_high.between(3, 13, inclusive="left")).sum()),
    "green_ticks_min": float(positions.d_green_ticks.min()),
    "requested_lots_counts": {str(k): int(v) for k, v in positions.d_requested_lots.value_counts(dropna=False).items()},
    "executed_lots_counts": {str(k): int(v) for k, v in positions.lots.value_counts(dropna=False).items()},
}

result = {
    "metadata": metadata,
    "overall": overall,
    "monthly": monthly_df.to_dict("records"),
    "exit_paths": path_df.to_dict("records"),
    "lots": lot_df.to_dict("records"),
    "first_repeat": first_df.to_dict("records"),
    "best_files": file_summary_df.nlargest(10, "net_pnl").to_dict("records"),
    "worst_files": file_summary_df.nsmallest(10, "net_pnl").to_dict("records"),
    "best_days": daily_df.nlargest(10, "net_pnl").to_dict("records"),
    "worst_days": daily_df.nsmallest(10, "net_pnl").to_dict("records"),
}

def json_default(value):
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if isinstance(value, float) and math.isnan(value):
        return None
    return str(value)

(OUT_DIR / "summary.json").write_text(json.dumps(result, indent=2, default=json_default), encoding="utf-8")
positions.to_csv(OUT_DIR / "positions.csv", index=False)
monthly_df.to_csv(OUT_DIR / "monthly.csv", index=False)
daily_df.to_csv(OUT_DIR / "daily.csv", index=False)
file_summary_df.to_csv(OUT_DIR / "files.csv", index=False)
path_df.to_csv(OUT_DIR / "exit_paths.csv", index=False)
lot_df.to_csv(OUT_DIR / "lots.csv", index=False)
first_df.to_csv(OUT_DIR / "first_repeat.csv", index=False)
metric_bins_df.to_csv(OUT_DIR / "metric_bins.csv", index=False)
candidate_df.to_csv(OUT_DIR / "avoid_candidates.csv", index=False)
file_df.to_csv(OUT_DIR / "file_log_counts.csv", index=False)

print(json.dumps(result, indent=2, default=json_default))
print("\nTOP DESCRIPTIVE AVOID CANDIDATES")
if not candidate_df.empty:
    print(candidate_df.head(30).to_string(index=False))
