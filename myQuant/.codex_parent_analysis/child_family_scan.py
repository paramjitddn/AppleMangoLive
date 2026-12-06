from pathlib import Path
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")

POS_COLS = [
    "source_file", "entry_time", "side", "terminal_class", "term_signed_points_used", "entry_decision_id",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3", "ema_fast_slope_points",
    "ema_slow_slope_points", "ema_gap_slope_points", "momentum_quality", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high", "adverse_session_velocity",
    "adverse_per_minute_last10", "adverse_per_trade_last5",
]
EXTRA_COLS = [
    "entry_decision_id", "ema_gap_delta_last3", "ema_gap_delta_last5", "momentum_delta_last3",
    "momentum_slope_last3", "green_ticks",
]

df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
extra = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=EXTRA_COLS)
df = df.merge(extra, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["entry_time_seconds"] = df.entry_time.dt.hour * 3600 + df.entry_time.dt.minute * 60 + df.entry_time.dt.second
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")

PARENTS = {
    "ADV_VEL": ("adverse_recent_velocity", -24.0, -22.0),
    "EMA_FAST": ("ema_fast_slope_points", 0.23, 0.28),
    "EMA_GAP_D5": ("ema_gap_delta_last5", 0.45, 0.47),
    "EMA_GAP_D5_WIDE": ("ema_gap_delta_last5", 0.44, 0.48),
    "ATR_D5": ("atr_delta_last5", -0.007, -0.004),
    "EMA_SLOW": ("ema_slow_slope_points", 0.06, 0.07),
    "EMA_GAP_SLOPE": ("ema_gap_slope_points", 0.12, 0.14),
    "MOM_QUALITY": ("momentum_quality", 90.0, 101.0),
}

FEATURES = [
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry", "atr",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3", "ema_fast_slope_points",
    "ema_slow_slope_points", "ema_gap_slope_points", "ema_gap_delta_last3", "ema_gap_delta_last5",
    "momentum_quality", "momentum_delta_last3", "momentum_slope_last3", "green_ticks",
    "adverse_recent_velocity", "adverse_points_recent_high", "adverse_points_session_high",
    "adverse_session_velocity", "adverse_per_minute_last10", "adverse_per_trade_last5",
    "entry_time_seconds",
]


def calc(mask):
    d = df.loc[mask & df.points.notna()].copy()
    y = d.points.to_numpy(float)
    if len(y) == 0:
        return None
    gains, losses = y[y > 0].sum(), -y[y < 0].sum()
    std = y.std(ddof=1) if len(y) > 1 else np.nan
    skew = np.nan
    if len(y) >= 3 and np.isfinite(std) and std > 0:
        skew = len(y) / ((len(y) - 1) * (len(y) - 2)) * np.sum(((y - y.mean()) / std) ** 3)
    file_net = d.groupby("source_file").points.sum()
    months = d.groupby("month").points.agg(["size", "sum", "mean"])
    sides = d[d.side.isin(["C", "P"])].groupby("side").points.agg(["size", "sum", "mean"])
    return {
        "n": len(d), "files": d.source_file.nunique(), "net": y.sum(), "avg": y.mean(),
        "med": np.median(y), "pf": gains / losses if losses else np.inf,
        "win": (y > 0).mean() * 100, "skew": skew, "p10": np.quantile(y, .10), "p90": np.quantile(y, .90),
        "tp2": (d.terminal_class == "TP2").mean() * 100,
        "pos_files": (file_net > 0).mean() * 100, "worst_loo": y.sum() - file_net.max(),
        "month_pos": int((months["sum"] > 0).sum()), "month_min_avg": months["mean"].min(),
        "c_avg": sides.loc["C", "mean"] if "C" in sides.index else np.nan,
        "p_avg": sides.loc["P", "mean"] if "P" in sides.index else np.nan,
    }


def intervals_for(parent_mask, metric):
    x = pd.to_numeric(df.loc[parent_mask, metric], errors="coerce").dropna()
    if x.nunique() < 3:
        return []
    intervals = set()
    # Exact half-open siblings for low-cardinality entry-time states.
    if x.nunique() <= 18:
        vals = np.sort(x.unique())
        for value in vals:
            if np.isfinite(value):
                high = np.nextafter(value, np.inf)
                intervals.add((float(value), float(high), "exact"))
    # Equal-count sibling partitions; tested at several resolutions to locate useful axes.
    for q in (3, 4, 5, 6):
        edges = np.unique(np.quantile(x, np.linspace(0, 1, q + 1)))
        for i in range(len(edges) - 1):
            low, high = float(edges[i]), float(edges[i + 1])
            if i == len(edges) - 2:
                high = float(np.nextafter(high, np.inf))
            if high > low:
                intervals.add((low, high, f"q{q}"))
    return sorted(intervals)


for parent_name, (parent_metric, parent_low, parent_high) in PARENTS.items():
    px = pd.to_numeric(df[parent_metric], errors="coerce")
    parent = px.ge(parent_low) & px.lt(parent_high) & df.points.notna()
    pstats = calc(parent)
    print(f"\n===== {parent_name} {parent_metric} [{parent_low},{parent_high}) =====")
    print(pd.Series(pstats).to_string())

    rows = []
    min_n = max(10, int(np.ceil(pstats["n"] * .08)))
    for metric in FEATURES:
        if metric == parent_metric:
            continue
        xall = pd.to_numeric(df[metric], errors="coerce")
        for low, high, scheme in intervals_for(parent, metric):
            mask = parent & xall.ge(low) & xall.lt(high)
            s = calc(mask)
            if not s or s["n"] < min_n or s["files"] < 8:
                continue
            rows.append({"axis": metric, "low": low, "high": high, "scheme": scheme, **s})
    out = pd.DataFrame(rows)
    if out.empty:
        print("NO CHILDREN")
        continue
    # One top row per axis to avoid a single metric dominating the display.
    eligible = out[(out.net > 0) & (out.pf > 1.15) & (out.worst_loo > 0)].copy()
    if eligible.empty:
        print("NO ELIGIBLE CHILDREN")
        continue
    eligible["rank_score"] = eligible["avg"] * np.sqrt(eligible["n"]) + np.maximum(eligible["skew"], 0) * 2
    best_by_axis = eligible.sort_values(["rank_score", "n"], ascending=[False, False]).drop_duplicates("axis")
    cols = [
        "axis", "low", "high", "scheme", "n", "files", "net", "avg", "pf", "win", "skew",
        "p10", "p90", "tp2", "pos_files", "worst_loo", "month_pos", "month_min_avg", "c_avg", "p_avg",
    ]
    print("\nTOP AXES")
    print(best_by_axis[cols].head(12).to_string(index=False))
    positive_skew = eligible[eligible["skew"] > 0].sort_values(["skew", "avg", "n"], ascending=[False, False, False])
    print("\nTOP POSITIVE-SKEW BINS")
    print(positive_skew[cols].head(15).to_string(index=False) if len(positive_skew) else "none")
