from pathlib import Path
import json
import math
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")

METRICS = [
    "atr",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "momentum_quality",
    "green_ticks",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
    "seconds_since_last_entry",
    "entry_time_seconds",
]

COLS = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used", "entry_decision_id",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "adverse_points_recent_high",
    "adverse_points_session_high", "atr", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "momentum_quality", "adverse_recent_velocity", "adverse_per_minute_last10",
    "adverse_per_trade_last5", "seconds_since_last_entry",
]

df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=COLS)
entry_extra = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=[
    "entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5",
    "momentum_delta_last3", "green_ticks",
])
df = df.merge(entry_extra, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["entry_time_seconds"] = (
    df["entry_time"].dt.hour * 3600 + df["entry_time"].dt.minute * 60 + df["entry_time"].dt.second
)
df["month"] = df["entry_time"].dt.month
y = pd.to_numeric(df["term_signed_points_used"], errors="coerce").to_numpy(float)
valid_y = np.isfinite(y)
file_codes, file_names = pd.factorize(df["source_file"], sort=True)
month_codes = df["month"].map({9: 0, 10: 1, 11: 2}).fillna(-1).astype(int).to_numpy()
side_codes = df["side"].map({"C": 0, "P": 1}).fillna(2).astype(int).to_numpy()

def pf(values):
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    return float(gains / losses) if losses > 0 else float("inf")

def skew(values):
    n = len(values)
    if n < 3:
        return np.nan
    mean = values.mean()
    std = values.std(ddof=1)
    if not np.isfinite(std) or std == 0:
        return 0.0
    return float((n / ((n - 1) * (n - 2))) * np.sum(((values - mean) / std) ** 3))

def summarize(mask, metric, low, high):
    idx = np.flatnonzero(mask)
    vals = y[idx]
    n = len(vals)
    net = float(vals.sum())
    avg = float(vals.mean())
    med = float(np.median(vals))
    file_net = np.bincount(file_codes[idx], weights=vals, minlength=len(file_names))
    file_n = np.bincount(file_codes[idx], minlength=len(file_names))
    present = file_n > 0
    months = []
    for code in range(3):
        mv = vals[month_codes[idx] == code]
        months.append({
            "n": int(len(mv)), "net": float(mv.sum()),
            "avg": float(mv.mean()) if len(mv) else np.nan,
        })
    sides = []
    for code in range(3):
        sv = vals[side_codes[idx] == code]
        sides.append({
            "n": int(len(sv)), "net": float(sv.sum()),
            "avg": float(sv.mean()) if len(sv) else np.nan,
        })
    worst_loo = float(net - file_net.max())
    pos_file_pct = float((file_net[present] > 0).mean() * 100)
    result = {
        "metric": metric, "low": float(low), "high": float(high), "positions": n,
        "files": int(present.sum()), "net_points": net, "avg_points": avg,
        "median_points": med, "points_pf": pf(vals), "win_rate_pct": float((vals > 0).mean() * 100),
        "skew": skew(vals), "p10": float(np.quantile(vals, .10)), "p90": float(np.quantile(vals, .90)),
        "positive_file_pct": pos_file_pct, "worst_loo_net_points": worst_loo,
        "sep_n": months[0]["n"], "sep_net": months[0]["net"], "sep_avg": months[0]["avg"],
        "oct_n": months[1]["n"], "oct_net": months[1]["net"], "oct_avg": months[1]["avg"],
        "nov_n": months[2]["n"], "nov_net": months[2]["net"], "nov_avg": months[2]["avg"],
        "call_n": sides[0]["n"], "call_net": sides[0]["net"], "call_avg": sides[0]["avg"],
        "put_n": sides[1]["n"], "put_net": sides[1]["net"], "put_avg": sides[1]["avg"],
        "missing_side_n": sides[2]["n"], "tp2_pct": float((df.loc[idx, "terminal_class"].to_numpy() == "TP2").mean() * 100),
    }
    month_avgs = [m["avg"] for m in months if m["n"] >= 8]
    result["months_positive"] = int(sum(m["net"] > 0 for m in months if m["n"] > 0))
    result["min_month_avg"] = float(min(month_avgs)) if month_avgs else np.nan
    result["score"] = (
        0.45 * result["avg_points"] + 0.35 * result["min_month_avg"]
        + 0.10 * math.log(max(result["points_pf"], 1e-6)) + 0.05 * result["skew"]
        + 0.05 * math.log1p(result["positions"]) / math.log(1000)
    )
    return result

candidates = []
masks = {}
widths = [1, 2, 3, 4, 5, 7, 10, 15]
for metric in METRICS:
    x = pd.to_numeric(df[metric], errors="coerce").to_numpy(float)
    good = valid_y & np.isfinite(x)
    values = x[good]
    if len(np.unique(values)) <= 15:
        unique = np.sort(np.unique(values))
        edges = np.r_[unique, np.nextafter(unique[-1], np.inf)]
        pairs = [(i, j) for i in range(len(unique)) for j in range(i + 1, min(i + 4, len(edges)))]
    else:
        edges = np.unique(np.quantile(values, np.linspace(0, 1, 101)))
        pairs = []
        for width in widths:
            pairs.extend((i, i + width) for i in range(0, len(edges) - width))
    for i, j in pairs:
        low, high = edges[i], edges[j]
        if not np.isfinite(low) or not np.isfinite(high) or high <= low:
            continue
        mask = good & (x >= low) & (x < high)
        n = int(mask.sum())
        if n < 40 or n > 1000:
            continue
        vals = y[mask]
        avg = float(vals.mean())
        if avg < 0.12 or vals.sum() <= 0:
            continue
        row = summarize(mask, metric, low, high)
        if row["files"] < 12 or min(row["sep_n"], row["oct_n"], row["nov_n"]) < 8:
            continue
        candidates.append(row)
        masks[(metric, float(low), float(high))] = mask

out = pd.DataFrame(candidates)
if out.empty:
    raise SystemExit("No candidates passed basic filters")

strong = out[
    (out.avg_points >= .35) & (out.points_pf >= 1.20) & (out["skew"] > 0)
    & (out.months_positive == 3) & (out.worst_loo_net_points > 0)
].sort_values(["score", "positions"], ascending=[False, False])

stable = out[
    (out.avg_points >= .25) & (out.points_pf >= 1.15)
    & (out.months_positive == 3) & (out.worst_loo_net_points > 0)
].sort_values(["score", "positions"], ascending=[False, False])

positive_skew = out[
    (out["skew"] > 0) & (out.points_pf >= 1.05)
].sort_values(["score", "positions"], ascending=[False, False])

ranked = out.sort_values(["score", "positions"], ascending=[False, False])

def overlap(a, b):
    ma = masks[(a.metric, float(a.low), float(a.high))]
    mb = masks[(b.metric, float(b.low), float(b.high))]
    inter = int((ma & mb).sum())
    return inter, inter / min(int(ma.sum()), int(mb.sum()))

selected = []
for row in stable.itertuples(index=False):
    if all(overlap(row, prev)[1] <= 0.10 for prev in selected):
        selected.append(row)
    if len(selected) >= 10:
        break

# Existing rules from the live snapshot, used only for overlap diagnostics.
slope = pd.to_numeric(df["entry_atr_slope_num"], errors="coerce").to_numpy(float)
ema = pd.to_numeric(df["entry_ema_gap_signed_num"], errors="coerce").to_numpy(float)
atr = pd.to_numeric(df["atr"], errors="coerce").to_numpy(float)
recent = pd.to_numeric(df["adverse_points_recent_high"], errors="coerce").to_numpy(float)
session = pd.to_numeric(df["adverse_points_session_high"], errors="coerce").to_numpy(float)
old_neg = valid_y & (slope >= -.03) & (slope < -.02) & (ema >= 0) & (ema < .05) & (atr >= .30) & (atr < .40) & (recent >= 4)
old_pos = valid_y & (slope >= 0) & (slope < .01) & (ema >= .05) & (ema < .10) & (atr >= .30) & (atr < .40) & (session >= 50) & (session < 100)

def compact(frame, n=30):
    cols = [
        "metric", "low", "high", "positions", "files", "net_points", "avg_points", "median_points",
        "points_pf", "win_rate_pct", "skew", "tp2_pct", "positive_file_pct", "worst_loo_net_points",
        "sep_net", "oct_net", "nov_net", "min_month_avg", "call_net", "put_net", "score",
    ]
    return frame[cols].head(n)

print(f"CANDIDATES_BASIC={len(out)} STRONG={len(strong)} STABLE={len(stable)} POSITIVE_SKEW={len(positive_skew)}")
print("\nTOP_STRONG")
print(compact(strong, 40).to_string(index=False))
print("\nTOP_POSITIVE_SKEW")
print(compact(positive_skew, 50).to_string(index=False))
print("\nTOP_STABLE")
print(compact(stable, 40).to_string(index=False))
print("\nBEST_BY_METRIC")
best_by_metric = ranked.groupby("metric", sort=False).head(1).sort_values("score", ascending=False)
print(compact(best_by_metric, 50).to_string(index=False))
print("\nGREEDY_NONOVERLAPPING")
selected_frame = pd.DataFrame([s._asdict() for s in selected])
if not selected_frame.empty:
    for s in selected:
        m = masks[(s.metric, float(s.low), float(s.high))]
        print(json.dumps({
            **{k: s._asdict()[k] for k in ["metric", "low", "high", "positions", "files", "net_points", "avg_points", "points_pf", "skew", "months_positive", "worst_loo_net_points", "score"]},
            "overlap_old_neg": int((m & old_neg).sum()),
            "overlap_old_pos": int((m & old_pos).sum()),
        }))

top_records = ranked.head(200).to_dict(orient="records")
selected_records = [s._asdict() for s in selected]
Path("parent_search_results.json").write_text(json.dumps({
    "basic_count": len(out), "strong_count": len(strong), "stable_count": len(stable),
    "top_ranked": top_records, "selected_nonoverlap": selected_records,
}, indent=2, default=float), encoding="utf-8")
