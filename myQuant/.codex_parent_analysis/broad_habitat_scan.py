from pathlib import Path
import json
import math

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

METRICS = [
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "seconds_since_last_entry",
    "atr", "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "ema_gap_delta_last3", "ema_gap_delta_last5", "momentum_delta_last3",
    "momentum_quality", "green_ticks", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high",
    "adverse_session_velocity", "adverse_per_minute_last10",
    "adverse_per_trade_last5", "entry_time_seconds",
]


def profit_factor(values):
    values = values[np.isfinite(values)]
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    return float(gains / losses) if losses else float("inf")


def summarize(mask):
    d = df.loc[mask].copy()
    n = len(d)
    if n == 0:
        return None
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    y = d.points.dropna().to_numpy(float)
    large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | d.points.le(-5.0)
    file_net = d.groupby("source_file").points.sum(min_count=1).fillna(0)
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "n": int(n), "points_n": int(len(y)), "files": int(d.source_file.nunique()),
        "net": float(np.nansum(y)), "avg": float(np.nanmean(y)),
        "pf": profit_factor(y), "median": float(np.nanmedian(y)),
        "skew": float(pd.Series(y).skew()),
        "bsl_pct": float(terminal.eq("BSL").mean() * 100),
        "large_pct": float(large.mean() * 100),
        "loss5_pct": float(d.points.le(-5.0).mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo": float(np.nansum(y) - file_net.max()),
        "months_positive": int((month["sum"] > 0).sum()),
        "min_month_avg": float(month["mean"].min()),
        "month": {str(int(k)): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in month.iterrows()},
        "side": {str(k): {c: float(v[c]) for c in ["size", "sum", "mean"]} for k, v in side.iterrows()},
    }


baseline = summarize(pd.Series(True, index=df.index))

candidates = []
masks = {}
for metric in METRICS:
    x = pd.to_numeric(df[metric], errors="coerce")
    valid = x.notna()
    values = x[valid]
    if values.nunique() <= 20:
        unique = np.sort(values.unique())
        edges = np.r_[unique, np.nextafter(unique[-1], np.inf)]
        pairs = []
        for i in range(len(unique)):
            for j in range(i + 1, len(edges)):
                pairs.append((float(edges[i]), float(edges[j])))
    else:
        edges = np.unique(np.quantile(values, np.linspace(0, 1, 101)))
        pairs = []
        for width in [3, 4, 5, 7, 10]:
            pairs.extend((float(edges[i]), float(edges[i + width])) for i in range(len(edges) - width))
    for low, high in pairs:
        if not np.isfinite(low) or not np.isfinite(high) or high <= low:
            continue
        mask = valid & x.ge(low) & x.lt(high)
        n = int(mask.sum())
        if n < 300 or n > 1000:
            continue
        s = summarize(mask)
        if s["avg"] < 0.10 or s["pf"] < 1.06 or s["net"] <= 35 or s["worst_loo"] <= 0:
            continue
        if s["months_positive"] < 2:
            continue
        if s["side"].get("C", {}).get("sum", 0) <= 0 or s["side"].get("P", {}).get("sum", 0) <= 0:
            continue
        if s["bsl_pct"] > 3.5 or s["large_pct"] > 29:
            continue
        s.update({"metric": metric, "low": low, "high": high})
        s["score"] = (
            0.55 * s["avg"]
            + 0.12 * math.log(max(s["pf"], 1e-9))
            + 0.08 * s["min_month_avg"]
            + 0.10 * (baseline["large_pct"] - s["large_pct"]) / baseline["large_pct"]
            + 0.07 * (baseline["bsl_pct"] - s["bsl_pct"]) / baseline["bsl_pct"]
            + 0.08 * math.log1p(s["n"]) / math.log(1001)
        )
        key = (metric, low, high)
        candidates.append(s)
        masks[key] = mask

ranked = pd.DataFrame(candidates).sort_values(["score", "n"], ascending=[False, False])

# Keep up to three materially different intervals per metric for the childability pass.
selected = []
for metric, group in ranked.groupby("metric", sort=False):
    metric_selected = []
    for row in group.itertuples(index=False):
        width = row.high - row.low
        if any(
            abs(row.low - prior.low) <= 0.20 * max(width, prior.high - prior.low)
            and abs(row.high - prior.high) <= 0.20 * max(width, prior.high - prior.low)
            for prior in metric_selected
        ):
            continue
        metric_selected.append(row)
        selected.append(row)
        if len(metric_selected) >= 3:
            break


def child_edges(parent_mask, metric):
    x = pd.to_numeric(df.loc[parent_mask, metric], errors="coerce").dropna()
    if x.nunique() < 4:
        return []
    if x.nunique() <= 20:
        unique = np.sort(x.unique())
        return list(zip(unique, np.r_[unique[1:], np.nextafter(unique[-1], np.inf)]))
    edges = np.unique(np.quantile(x, np.linspace(0, 1, 7)))
    return list(zip(edges[:-1], edges[1:]))


childability = {}
for parent in selected:
    key = (parent.metric, float(parent.low), float(parent.high))
    parent_mask = masks[key]
    fertile_axes = []
    separating_axes = []
    positive_skew_axes = []
    top_children = []
    for child_metric in METRICS:
        if child_metric == parent.metric:
            continue
        bins = []
        child_x = pd.to_numeric(df[child_metric], errors="coerce")
        for low, high in child_edges(parent_mask, child_metric):
            child_mask = parent_mask & child_x.ge(low) & child_x.lt(high)
            s = summarize(child_mask)
            if s is None or s["n"] < 40 or s["files"] < 12:
                continue
            s.update({"metric": child_metric, "low": float(low), "high": float(high)})
            bins.append(s)
        if not bins:
            continue
        good = [
            b for b in bins
            if b["avg"] >= 0.40 and b["pf"] >= 1.22 and b["worst_loo"] > 0
            and b["large_pct"] <= min(22.0, parent.large_pct)
            and b["months_positive"] >= 2
        ]
        bad = [b for b in bins if b["avg"] <= -0.25 or b["pf"] <= 0.85]
        if good:
            fertile_axes.append(child_metric)
            best = max(good, key=lambda b: (b["avg"] + 0.10 * b["skew"] - 0.01 * b["large_pct"], b["n"]))
            top_children.append(best)
            if any(b["skew"] > 0 for b in good):
                positive_skew_axes.append(child_metric)
        if good and bad:
            separating_axes.append(child_metric)
    top_children.sort(
        key=lambda b: (b["skew"] > 0, b["avg"] + 0.10 * b["skew"] - 0.01 * b["large_pct"], b["n"]),
        reverse=True,
    )
    childability[str(key)] = {
        "fertile_axis_count": len(set(fertile_axes)),
        "separating_axis_count": len(set(separating_axes)),
        "positive_skew_axis_count": len(set(positive_skew_axes)),
        "fertile_axes": sorted(set(fertile_axes)),
        "separating_axes": sorted(set(separating_axes)),
        "positive_skew_axes": sorted(set(positive_skew_axes)),
        "top_children": top_children[:8],
    }


records = []
for parent in selected:
    row = parent._asdict()
    key = str((parent.metric, float(parent.low), float(parent.high)))
    row["childability"] = childability[key]
    row["habitat_score"] = float(
        parent.score
        + 0.025 * min(childability[key]["fertile_axis_count"], 8)
        + 0.035 * min(childability[key]["separating_axis_count"], 6)
        + 0.025 * min(childability[key]["positive_skew_axis_count"], 5)
    )
    records.append(row)

records.sort(key=lambda r: (r["habitat_score"], r["n"]), reverse=True)

Path(".codex_parent_analysis/broad_habitat_scan.json").write_text(
    json.dumps({"baseline": baseline, "parents": records}, indent=2, allow_nan=True),
    encoding="utf-8",
)

print(f"CANDIDATES={len(candidates)} SELECTED={len(records)}")
for row in records[:40]:
    c = row["childability"]
    print(json.dumps({
        "metric": row["metric"], "low": row["low"], "high": row["high"],
        "n": row["n"], "net": round(row["net"], 2), "avg": round(row["avg"], 4),
        "pf": round(row["pf"], 3), "skew": round(row["skew"], 3),
        "bsl": round(row["bsl_pct"], 2), "large": round(row["large_pct"], 2),
        "months": row["months_positive"], "min_month": round(row["min_month_avg"], 3),
        "fertile_axes": c["fertile_axis_count"], "separating_axes": c["separating_axis_count"],
        "positive_skew_axes": c["positive_skew_axis_count"],
        "habitat_score": round(row["habitat_score"], 4),
    }))
