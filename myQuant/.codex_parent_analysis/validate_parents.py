from pathlib import Path
import json
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used", "entry_decision_id",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last5", "atr_pct_change_last3", "ema_fast_slope_points", "ema_slow_slope_points",
    "ema_gap_slope_points", "momentum_quality", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high", "adverse_per_minute_last10",
    "adverse_per_trade_last5",
]
EXTRA_COLS = [
    "entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5", "momentum_delta_last3", "green_ticks",
]
df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
extra = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=EXTRA_COLS)
df = df.merge(extra, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["entry_time_seconds"] = df.entry_time.dt.hour * 3600 + df.entry_time.dt.minute * 60 + df.entry_time.dt.second
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")

PARENTS = {
    "ATR_D5_TIGHT": ("atr_delta_last5", -0.007, -0.004),
    "ATR_D5_PLATEAU": ("atr_delta_last5", -0.010, 0.000),
    "EMA_GAP_D5_TIGHT": ("ema_gap_delta_last5", 0.45, 0.47),
    "EMA_GAP_D5_PLATEAU": ("ema_gap_delta_last5", 0.44, 0.48),
    "EMA_FAST_SLOPE": ("ema_fast_slope_points", 0.23, 0.28),
    "EMA_GAP_SLOPE_SUPPORTED": ("ema_gap_slope_points", 0.12, 0.14),
    "EMA_SLOW_SLOPE": ("ema_slow_slope_points", 0.06, 0.07),
    "ADVERSE_RECENT_VEL": ("adverse_recent_velocity", -24.0, -22.0),
    "MOMENTUM_QUALITY": ("momentum_quality", 90.0, 101.0),
}

def calc(mask):
    d = df.loc[mask & df.points.notna()].copy()
    y = d.points.to_numpy(float)
    if len(y) == 0:
        return {
            "positions": 0, "files": 0, "net_points": 0.0, "avg_points": np.nan,
            "median_points": np.nan, "pf": np.nan, "win_rate_pct": np.nan, "skew": np.nan,
            "tp2_pct": np.nan, "positive_file_pct": np.nan, "worst_loo_net": np.nan,
            "month": {}, "side": {},
        }
    gains = y[y > 0].sum()
    losses = -y[y < 0].sum()
    std = y.std(ddof=1) if len(y) > 1 else np.nan
    skew = 0.0 if len(y) < 3 or not np.isfinite(std) or std == 0 else len(y) / ((len(y)-1)*(len(y)-2)) * np.sum(((y-y.mean())/std)**3)
    file_net = d.groupby("source_file").points.sum()
    by_month = d.groupby("month").points.agg(["size", "sum", "mean"])
    by_side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "positions": len(d), "files": d.source_file.nunique(), "net_points": y.sum(), "avg_points": y.mean(),
        "median_points": np.median(y), "pf": gains/losses if losses else np.inf,
        "win_rate_pct": (y > 0).mean()*100, "skew": skew, "tp2_pct": (d.terminal_class == "TP2").mean()*100,
        "positive_file_pct": (file_net > 0).mean()*100, "worst_loo_net": y.sum()-file_net.max(),
        "month": by_month.to_dict(orient="index"), "side": by_side.to_dict(orient="index"),
    }

def cluster_bootstrap(mask, iterations=3000, seed=7319):
    d = df.loc[mask & df.points.notna(), ["source_file", "points"]]
    groups = [g.points.to_numpy(float) for _, g in d.groupby("source_file")]
    rng = np.random.default_rng(seed)
    avgs = np.empty(iterations)
    for i in range(iterations):
        picked = rng.integers(0, len(groups), len(groups))
        values = np.concatenate([groups[j] for j in picked])
        avgs[i] = values.mean()
    return {"avg_low95": np.quantile(avgs, .025), "avg_high95": np.quantile(avgs, .975), "p_avg_positive": (avgs > 0).mean()}

results = {}
for name, (metric, low, high) in PARENTS.items():
    x = pd.to_numeric(df[metric], errors="coerce")
    mask = x.ge(low) & x.lt(high)
    base = calc(mask)
    base["metric"] = metric
    base["low"] = low
    base["high"] = high
    base["bootstrap"] = cluster_bootstrap(mask, seed=7319 + len(results))
    width = high - low
    perturb = []
    for dl in (-.10, 0, .10):
        for dh in (-.10, 0, .10):
            plow, phigh = low + dl*width, high + dh*width
            if phigh <= plow:
                continue
            pmask = x.ge(plow) & x.lt(phigh)
            p = calc(pmask)
            perturb.append({"low": plow, "high": phigh, "n": p["positions"], "avg": p["avg_points"], "pf": p["pf"], "net": p["net_points"]})
    base["boundary_perturbation"] = {
        "tests": len(perturb), "min_avg": min(p["avg"] for p in perturb), "max_avg": max(p["avg"] for p in perturb),
        "min_pf": min(p["pf"] for p in perturb), "max_pf": max(p["pf"] for p in perturb),
        "all_net_positive": all(p["net"] > 0 for p in perturb), "details": perturb,
    }
    results[name] = base

for name, result in results.items():
    print(f"\n===== {name} =====")
    compact_result = {k: v for k, v in result.items() if k != "boundary_perturbation"}
    compact_result["boundary_perturbation"] = {
        k: v for k, v in result["boundary_perturbation"].items() if k != "details"
    }
    print(json.dumps(compact_result, indent=2, default=float))

# Find disjoint secondary bands inside the two most useful parent plateaus.
SECONDARY = [
    "atr", "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry",
    "ema_gap_slope_points", "ema_gap_delta_last5", "momentum_delta_last3", "momentum_quality",
    "adverse_recent_velocity", "adverse_points_recent_high", "adverse_points_session_high",
    "adverse_per_minute_last10", "adverse_per_trade_last5", "green_ticks", "entry_time_seconds",
]

for parent_name in ["EMA_FAST_SLOPE", "EMA_GAP_SLOPE_SUPPORTED", "ATR_D5_PLATEAU", "ADVERSE_RECENT_VEL"]:
    metric, low, high = PARENTS[parent_name]
    px = pd.to_numeric(df[metric], errors="coerce")
    parent = px.ge(low) & px.lt(high) & df.points.notna()
    children = []
    for child_metric in SECONDARY:
        if child_metric == metric:
            continue
        x = pd.to_numeric(df.loc[parent, child_metric], errors="coerce")
        valid = x.dropna()
        if valid.nunique() < 4:
            continue
        if valid.nunique() <= 15:
            edges = np.r_[np.sort(valid.unique()), np.nextafter(valid.max(), np.inf)]
        else:
            edges = np.unique(np.quantile(valid, np.linspace(0, 1, 9)))
        for i in range(len(edges)-1):
            c_low, c_high = edges[i], edges[i+1]
            child = parent & pd.to_numeric(df[child_metric], errors="coerce").ge(c_low) & pd.to_numeric(df[child_metric], errors="coerce").lt(c_high)
            stats = calc(child)
            if stats["positions"] < 18 or stats["files"] < 10:
                continue
            stats.update({"child_metric": child_metric, "child_low": c_low, "child_high": c_high})
            children.append(stats)
    child_frame = pd.DataFrame(children)
    print(f"\n===== CHILDREN {parent_name} =====")
    if child_frame.empty:
        print("none")
        continue
    stable_children = child_frame[
        (child_frame.avg_points > .50) & (child_frame.pf > 1.25)
        & (child_frame.worst_loo_net > 0)
    ].sort_values(["avg_points", "positions"], ascending=[False, False])
    print(stable_children[[
        "child_metric", "child_low", "child_high", "positions", "files", "net_points", "avg_points",
        "median_points", "pf", "win_rate_pct", "skew", "tp2_pct", "positive_file_pct", "worst_loo_net",
    ]].head(40).to_string(index=False))

Path("validated_parents.json").write_text(json.dumps(results, indent=2, default=float), encoding="utf-8")
