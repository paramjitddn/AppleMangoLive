from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POSITION_COLUMNS = [
    "source_file",
    "entry_time",
    "side",
    "terminal_class",
    "term_signed_points_used",
    "entry_decision_id",
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "atr",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "momentum_quality",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
]

ENTRY_COLUMNS = [
    "entry_decision_id",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "green_ticks",
]


df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POSITION_COLUMNS)
entry = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLUMNS)
df = df.merge(entry, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["entry_time_seconds"] = (
    df.entry_time.dt.hour * 3600
    + df.entry_time.dt.minute * 60
    + df.entry_time.dt.second
)
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")


CANDIDATES = {
    "Recent velocity pocket": ("adverse_recent_velocity", -24.0, -22.0),
    "ATR contraction pocket": ("atr_delta_last5", -0.007, -0.004),
    "EMA gap acceleration": ("ema_gap_delta_last5", 0.45, 0.47),
    "Fast EMA slope": ("ema_fast_slope_points", 0.23, 0.28),
    "ATR level": ("atr", 0.37, 0.38),
    "Recent adverse high": ("adverse_points_recent_high", 2.20, 2.30),
    "Entry spacing": ("seconds_since_last_entry", 65.0, 73.0),
    "Morning clock": ("entry_time_seconds", 36540.0, 36780.0),
    "Afternoon clock": ("entry_time_seconds", 52260.0, 52560.0),
    "Slow EMA slope low": ("ema_slow_slope_points", 0.065, 0.069),
    "Slow EMA slope high": ("ema_slow_slope_points", 0.185, 0.215),
    "Positive ATR expansion": ("atr_delta_last5", 0.175, 0.195),
    "Gap slope": ("ema_gap_slope_points", 0.125, 0.135),
    "Momentum quality": ("momentum_quality", 90.0, 101.0),
    "Green ticks": ("green_ticks", 9.0, 11.0),
    "Adverse per minute": ("adverse_per_minute_last10", -5.25, -5.00),
    "Adverse per trade": ("adverse_per_trade_last5", 3.45, 3.70),
}


def pf(values):
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    return float(gains / losses) if losses else float("inf")


def summarize(mask):
    d = df.loc[mask & df.points.notna()].copy()
    y = d.points.to_numpy(float)
    if len(y) == 0:
        return {"n": 0}
    file_net = d.groupby("source_file").points.sum()
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "n": int(len(d)),
        "files": int(d.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "median": float(np.median(y)),
        "pf": pf(y),
        "win_pct": float((y > 0).mean() * 100),
        "skew": float(pd.Series(y).skew()),
        "p10": float(np.quantile(y, 0.10)),
        "p90": float(np.quantile(y, 0.90)),
        "tp2_pct": float((d.terminal_class == "TP2").mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo_net": float(y.sum() - file_net.max()),
        "month_nets": {str(int(k)): float(v) for k, v in month["sum"].items()},
        "month_avgs": {str(int(k)): float(v) for k, v in month["mean"].items()},
        "side_nets": {str(k): float(v) for k, v in side["sum"].items()},
        "side_avgs": {str(k): float(v) for k, v in side["mean"].items()},
    }


def cluster_bootstrap(mask, iterations=2500, seed=8147):
    d = df.loc[mask & df.points.notna(), ["source_file", "points"]]
    groups = [g.points.to_numpy(float) for _, g in d.groupby("source_file")]
    rng = np.random.default_rng(seed)
    avgs = np.empty(iterations)
    for i in range(iterations):
        chosen = rng.integers(0, len(groups), len(groups))
        values = np.concatenate([groups[j] for j in chosen])
        avgs[i] = values.mean()
    return {
        "low95": float(np.quantile(avgs, 0.025)),
        "high95": float(np.quantile(avgs, 0.975)),
        "p_positive": float((avgs > 0).mean()),
    }


def candidate_mask(metric, low, high):
    x = pd.to_numeric(df[metric], errors="coerce")
    return x.ge(low) & x.lt(high)


results = {}
masks = {}
for i, (name, (metric, low, high)) in enumerate(CANDIDATES.items()):
    mask = candidate_mask(metric, low, high)
    masks[name] = mask
    stats = summarize(mask)
    stats.update({"metric": metric, "low": low, "high": high})
    stats["bootstrap"] = cluster_bootstrap(mask, seed=8147 + i)
    width = high - low
    perturbations = []
    for low_shift in (-0.10, 0.0, 0.10):
        for high_shift in (-0.10, 0.0, 0.10):
            p_low = low + low_shift * width
            p_high = high + high_shift * width
            if p_high <= p_low:
                continue
            p_stats = summarize(candidate_mask(metric, p_low, p_high))
            perturbations.append(
                {
                    "low": p_low,
                    "high": p_high,
                    "n": p_stats.get("n", 0),
                    "net": p_stats.get("net"),
                    "avg": p_stats.get("avg"),
                    "pf": p_stats.get("pf"),
                }
            )
    stats["boundary"] = {
        "all_positive": all(row["net"] is not None and row["net"] > 0 for row in perturbations),
        "min_avg": min(row["avg"] for row in perturbations if row["avg"] is not None),
        "max_avg": max(row["avg"] for row in perturbations if row["avg"] is not None),
        "min_pf": min(row["pf"] for row in perturbations if row["pf"] is not None),
        "details": perturbations,
    }
    results[name] = stats


# Current two enabled rules, for diagnostic overlap only.
slope = pd.to_numeric(df.entry_atr_slope_num, errors="coerce")
gap = pd.to_numeric(df.entry_ema_gap_signed_num, errors="coerce")
atr = pd.to_numeric(df.atr, errors="coerce")
recent = pd.to_numeric(df.adverse_points_recent_high, errors="coerce")
session = pd.to_numeric(df.adverse_points_session_high, errors="coerce")
old_negative = (
    slope.ge(-0.03) & slope.lt(-0.02) & gap.ge(0) & gap.lt(0.05)
    & atr.ge(0.30) & atr.lt(0.40) & recent.ge(4)
)
old_positive = (
    slope.ge(0) & slope.lt(0.01) & gap.ge(0.05) & gap.lt(0.10)
    & atr.ge(0.30) & atr.lt(0.40) & session.ge(50) & session.lt(100)
)

for name in results:
    results[name]["overlap_existing_negative"] = int((masks[name] & old_negative).sum())
    results[name]["overlap_existing_positive"] = int((masks[name] & old_positive).sum())


overlap = {}
names = list(CANDIDATES)
for i, left in enumerate(names):
    for right in names[i + 1:]:
        intersection = int((masks[left] & masks[right]).sum())
        smaller = min(int(masks[left].sum()), int(masks[right].sum()))
        union = int((masks[left] | masks[right]).sum())
        overlap[f"{left} || {right}"] = {
            "intersection": intersection,
            "pct_of_smaller": float(intersection / smaller * 100) if smaller else 0.0,
            "jaccard_pct": float(intersection / union * 100) if union else 0.0,
        }


CHILD_METRICS = [
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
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
    "entry_time_seconds",
]

children = {}
for parent_name, (parent_metric, _, _) in CANDIDATES.items():
    parent_mask = masks[parent_name] & df.points.notna()
    parent_rows = int(parent_mask.sum())
    if parent_rows < 50:
        continue
    candidates = []
    for metric in CHILD_METRICS:
        if metric == parent_metric:
            continue
        x = pd.to_numeric(df.loc[parent_mask, metric], errors="coerce").dropna()
        if x.nunique() < 4:
            continue
        if x.nunique() <= 15:
            unique = np.sort(x.unique())
            edges = np.r_[unique, np.nextafter(unique[-1], np.inf)]
        else:
            edges = np.unique(np.quantile(x, np.linspace(0, 1, 7)))
        for j in range(len(edges) - 1):
            low, high = float(edges[j]), float(edges[j + 1])
            mask = parent_mask & candidate_mask(metric, low, high)
            stats = summarize(mask)
            if stats.get("n", 0) < max(12, int(parent_rows * 0.10)) or stats.get("files", 0) < 8:
                continue
            if stats["net"] <= 0 or stats["worst_loo_net"] <= 0:
                continue
            stats.update({"metric": metric, "low": low, "high": high})
            stats["potential_score"] = (
                stats["avg"]
                + 0.15 * max(stats["skew"], -1.0)
                + 0.05 * np.log1p(stats["n"])
            )
            candidates.append(stats)
    candidates.sort(
        key=lambda row: (row["skew"] > 0, row["potential_score"], row["n"]),
        reverse=True,
    )
    children[parent_name] = candidates[:8]


output = {"parents": results, "pairwise_overlap": overlap, "children": children}
Path(".codex_parent_analysis/alternative_parents.json").write_text(
    json.dumps(output, indent=2, allow_nan=True), encoding="utf-8"
)

summary = []
for name, stats in results.items():
    summary.append(
        {
            "name": name,
            "metric": stats["metric"],
            "range": f"[{stats['low']}, {stats['high']})",
            "n": stats["n"],
            "files": stats["files"],
            "net": round(stats["net"], 2),
            "avg": round(stats["avg"], 4),
            "pf": round(stats["pf"], 3),
            "skew": round(stats["skew"], 3),
            "months": "/".join(f"{v:.1f}" for v in stats["month_nets"].values()),
            "sides": "/".join(f"{v:.1f}" for v in stats["side_nets"].values()),
            "boot_low": round(stats["bootstrap"]["low95"], 3),
            "boundary_min_avg": round(stats["boundary"]["min_avg"], 3),
            "existing_overlap": stats["overlap_existing_negative"] + stats["overlap_existing_positive"],
        }
    )

print(pd.DataFrame(summary).sort_values(["avg", "n"], ascending=[False, False]).to_string(index=False))
