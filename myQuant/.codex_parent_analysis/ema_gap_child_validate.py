from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class",
    "term_signed_points_used", "entry_decision_id", "entry_atr_slope_num",
    "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last5", "ema_gap_slope_points", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high",
    "adverse_per_trade_last5",
]
ENTRY_COLS = ["entry_decision_id", "momentum_delta_last3"]


df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
entry = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLS)
df = df.merge(entry, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["entry_time_seconds"] = (
    df.entry_time.dt.hour * 3600
    + df.entry_time.dt.minute * 60
    + df.entry_time.dt.second
)
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")
parent = df.entry_ema_gap_signed_num.ge(0.325) & df.entry_ema_gap_signed_num.lt(0.475)


def pf(y):
    y = np.asarray(y, float)
    y = y[np.isfinite(y)]
    loss = -y[y < 0].sum()
    return float(y[y > 0].sum() / loss) if loss else float("inf")


def cluster_bootstrap(d, reps=3000, seed=2718):
    file_sums = d.groupby("source_file").points.agg(["sum", "count"])
    values = file_sums[["sum", "count"]].to_numpy(float)
    rng = np.random.default_rng(seed)
    means = np.empty(reps)
    for i in range(reps):
        draw = values[rng.integers(0, len(values), size=len(values))]
        means[i] = draw[:, 0].sum() / max(draw[:, 1].sum(), 1)
    return [float(v) for v in np.quantile(means, [0.025, 0.5, 0.975])]


def summarize(mask, bootstrap=True):
    d = df.loc[mask].copy()
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | d.points.le(-5.0)
    y = d.points.dropna().to_numpy(float)
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    result = {
        "n": int(len(d)), "points_n": int(len(y)), "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)), "avg": float(np.nanmean(y)), "pf": pf(y),
        "skew": float(pd.Series(y).skew()),
        "bsl": float(terminal.eq("BSL").mean() * 100),
        "large": float(large.mean() * 100),
        "loss5": float(d.points.le(-5).mean() * 100),
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "month": {str(int(k)): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in month.iterrows()},
        "side": {str(k): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in side.iterrows()},
    }
    if bootstrap and len(d):
        result["boot_avg_95"] = cluster_bootstrap(d)
    return result


CANDIDATES = [
    ("adverse_per_trade useful plateau", "adverse_per_trade_last5", 0.0, 1.55, [
        (0.0, 1.45), (0.0, 1.50), (0.0, 1.60), (0.0, 1.65),
        (0.10, 1.50), (0.10, 1.60),
    ]),
    ("entry ATR slope interior", "entry_atr_slope_num", -0.030, 0.030, [
        (-0.035, 0.030), (-0.030, 0.025), (-0.030, 0.035),
        (-0.025, 0.030), (-0.035, 0.035),
    ]),
    ("ATR level", "atr", 0.20, 0.29, [
        (0.19, 0.29), (0.20, 0.28), (0.20, 0.30),
        (0.21, 0.29), (0.19, 0.30),
    ]),
    ("entry spacing", "seconds_since_last_entry", 22.0, 78.0, [
        (22, 76), (22, 80), (30, 78), (40, 78), (45, 80),
    ]),
    ("late-day time", "entry_time_seconds", 43800.0, 54600.0, [
        (43200, 54600), (43800, 54000), (43200, 54000),
        (44100, 54600), (43800, 54300),
    ]),
    ("negative momentum delta", "momentum_delta_last3", -50.0, 0.0, [
        (-60, 0), (-50, 10), (-40, 0), (-50, -10), (-60, 10),
    ]),
    ("ATR delta center", "atr_delta_last5", -0.010, 0.045, [
        (-0.015, 0.045), (-0.010, 0.040), (-0.010, 0.050),
        (-0.005, 0.045), (-0.015, 0.050),
    ]),
    ("EMA-gap slope negative", "ema_gap_slope_points", -1.0, 0.001, [
        (-1.0, 0.0), (-0.5, 0.0), (-1.0, 0.005),
        (-0.5, 0.005), (-0.25, 0.0),
    ]),
    ("EMA-gap slope upper", "ema_gap_slope_points", 0.070, 0.145, [
        (0.065, 0.145), (0.070, 0.140), (0.075, 0.145),
        (0.065, 0.150), (0.075, 0.140),
    ]),
    ("recent adverse high low", "adverse_points_recent_high", 0.0, 4.0, [
        (0, 3.75), (0, 4.25), (0.25, 4), (0, 4.5), (0.5, 4),
    ]),
    ("session adverse high pocket", "adverse_points_session_high", 31.0, 47.0, [
        (30, 47), (31, 46), (31, 48), (32, 47), (30, 48),
    ]),
]


results = []
for name, metric, low, high, variants in CANDIDATES:
    x = pd.to_numeric(df[metric], errors="coerce")
    mask = parent & x.ge(low) & x.lt(high)
    complement = parent & x.notna() & ~(x.ge(low) & x.lt(high))
    row = {
        "name": name, "metric": metric, "low": low, "high": high,
        "stats": summarize(mask), "complement": summarize(complement, bootstrap=False),
    }
    nearby = []
    for vlow, vhigh in variants:
        vm = parent & x.ge(vlow) & x.lt(vhigh)
        s = summarize(vm, bootstrap=False)
        nearby.append({"low": vlow, "high": vhigh, "stats": s})
    row["nearby"] = nearby
    row["boundary_positive"] = sum(v["stats"]["avg"] > 0 and v["stats"]["worst_loo"] > 0 for v in nearby)
    row["boundary_total"] = len(nearby)
    row["boundary_min_avg"] = min(v["stats"]["avg"] for v in nearby)
    results.append(row)

Path(".codex_parent_analysis/ema_gap_child_validate.json").write_text(
    json.dumps({"parent": summarize(parent), "candidates": results}, indent=2, allow_nan=True),
    encoding="utf-8",
)

for row in results:
    s = row["stats"]
    c = row["complement"]
    print(json.dumps({
        "name": row["name"], "range": [row["low"], row["high"]],
        "n": s["n"], "net": round(s["net"], 2), "avg": round(s["avg"], 3),
        "pf": round(s["pf"], 3), "skew": round(s["skew"], 3),
        "bsl": round(s["bsl"], 2), "large": round(s["large"], 2),
        "loss5": round(s["loss5"], 2), "loo": round(s["worst_loo"], 2),
        "boot": [round(x, 3) for x in s["boot_avg_95"]],
        "boundary": f'{row["boundary_positive"]}/{row["boundary_total"]}',
        "boundary_min_avg": round(row["boundary_min_avg"], 3),
        "months": {k: round(v["sum"], 1) for k, v in s["month"].items()},
        "sides": {k: round(v["sum"], 1) for k, v in s["side"].items()},
        "complement": {
            "n": c["n"], "avg": round(c["avg"], 3), "pf": round(c["pf"], 3),
            "bsl": round(c["bsl"], 2), "large": round(c["large"], 2),
            "loss5": round(c["loss5"], 2),
        },
    }))
