from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "large_adverse",
    "term_signed_points_used", "entry_decision_id", "entry_atr_slope_num",
    "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "momentum_quality", "adverse_recent_velocity", "adverse_points_recent_high",
    "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5",
]

ENTRY_COLS = [
    "entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5",
    "momentum_delta_last3", "green_ticks",
]

METRICS = [
    "entry_atr_slope_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "ema_gap_delta_last3", "ema_gap_delta_last5", "momentum_delta_last3",
    "momentum_quality", "green_ticks", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high",
    "adverse_session_velocity", "adverse_per_minute_last10",
    "adverse_per_trade_last5", "entry_time_seconds",
]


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


def pf(values):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    return float(gains / losses) if losses else float("inf")


def summarize(mask):
    d = df.loc[mask].copy()
    if d.empty:
        return None
    y = d.points.dropna().to_numpy(float)
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | d.points.le(-5.0)
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    return {
        "n": int(len(d)),
        "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)),
        "avg": float(np.nanmean(y)),
        "pf": pf(y),
        "skew": float(pd.Series(y).skew()),
        "bsl": float(terminal.eq("BSL").mean() * 100),
        "large": float(large.mean() * 100),
        "loss5": float(d.points.le(-5.0).mean() * 100),
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "months_positive": int((month["sum"] > 0).sum()),
        "min_month_avg": float(month["mean"].min()),
        "call_net": float(side.loc["C", "sum"]) if "C" in side.index else 0.0,
        "put_net": float(side.loc["P", "sum"]) if "P" in side.index else 0.0,
        "month": {
            str(int(k)): {c: float(v[c]) for c in ["size", "sum", "mean"]}
            for k, v in month.iterrows()
        },
        "side": {
            str(k): {c: float(v[c]) for c in ["size", "sum", "mean"]}
            for k, v in side.iterrows()
        },
    }


parent = df.entry_ema_gap_signed_num.ge(0.325) & df.entry_ema_gap_signed_num.lt(0.475)
parent_summary = summarize(parent)


def quantile_bins(metric):
    x = pd.to_numeric(df.loc[parent, metric], errors="coerce").dropna()
    if x.nunique() < 4:
        return []
    if x.nunique() <= 20:
        vals = np.sort(x.unique())
        # Group discrete values into up to six contiguous, near-equal-count bins.
        counts = x.value_counts().sort_index()
        target = len(x) / 6.0
        bins = []
        start = vals[0]
        running = 0
        for i, value in enumerate(vals):
            running += int(counts.loc[value])
            if running >= target and len(bins) < 5:
                nxt = vals[i + 1] if i + 1 < len(vals) else np.nextafter(value, np.inf)
                bins.append((float(start), float(nxt)))
                if i + 1 < len(vals):
                    start = vals[i + 1]
                running = 0
        bins.append((float(start), float(np.nextafter(vals[-1], np.inf))))
        return bins
    edges = np.unique(np.quantile(x, np.linspace(0, 1, 7)))
    if len(edges) < 3:
        return []
    edges[-1] = np.nextafter(edges[-1], np.inf)
    return [(float(a), float(b)) for a, b in zip(edges[:-1], edges[1:])]


axes = []
for metric in METRICS:
    x = pd.to_numeric(df[metric], errors="coerce")
    bins = []
    for low, high in quantile_bins(metric):
        mask = parent & x.ge(low) & x.lt(high)
        s = summarize(mask)
        if s is None:
            continue
        s.update({"low": low, "high": high})
        s["strict"] = bool(
            s["n"] >= 40
            and s["avg"] >= 0.20
            and s["pf"] >= 1.10
            and s["worst_loo"] > 0
            and s["bsl"] <= 2.324
            and s["large"] <= 24.061
            and s["loss5"] <= 11.290
        )
        bins.append(s)
    if not bins:
        continue
    avgs = np.array([b["avg"] for b in bins], dtype=float)
    strict = [b for b in bins if b["strict"]]
    positive_skew = [b for b in strict if b["skew"] > 0]
    negatives = [b for b in bins if b["avg"] < 0 or b["pf"] < 1]
    stable = [
        b for b in strict
        if b["months_positive"] == 3 and b["call_net"] > 0 and b["put_net"] > 0
    ]
    score = (
        1.5 * len(strict)
        + 1.0 * len(stable)
        + 0.8 * len(positive_skew)
        + 0.8 * len(negatives)
        + 2.0 * float(np.nanstd(avgs))
    )
    axes.append({
        "metric": metric,
        "score": float(score),
        "strict_count": len(strict),
        "stable_count": len(stable),
        "positive_skew_count": len(positive_skew),
        "negative_count": len(negatives),
        "avg_range": float(np.nanmax(avgs) - np.nanmin(avgs)),
        "bins": bins,
    })

axes.sort(key=lambda a: (a["score"], a["strict_count"], a["avg_range"]), reverse=True)

out = {"parent": parent_summary, "axes": axes}
Path(".codex_parent_analysis/ema_gap_next_layer_scan.json").write_text(
    json.dumps(out, indent=2, allow_nan=True), encoding="utf-8"
)

print("PARENT", json.dumps({k: parent_summary[k] for k in ["n", "net", "avg", "pf", "skew", "bsl", "large", "loss5"]}))
for axis in axes:
    print(json.dumps({
        "metric": axis["metric"],
        "score": round(axis["score"], 3),
        "strict": axis["strict_count"],
        "stable": axis["stable_count"],
        "pos_skew": axis["positive_skew_count"],
        "negative": axis["negative_count"],
        "avg_range": round(axis["avg_range"], 3),
        "bins": [
            {
                "range": [round(b["low"], 6), round(b["high"], 6)],
                "n": b["n"], "avg": round(b["avg"], 3), "pf": round(b["pf"], 2),
                "skew": round(b["skew"], 2), "bsl": round(b["bsl"], 2),
                "large": round(b["large"], 2), "loss5": round(b["loss5"], 2),
                "strict": b["strict"], "months": b["months_positive"],
                "call": round(b["call_net"], 1), "put": round(b["put_net"], 1),
            }
            for b in axis["bins"]
        ],
    }))
