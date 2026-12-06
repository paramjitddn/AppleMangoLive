from pathlib import Path
import json
import math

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
    "large_adverse",
    "term_signed_points_used",
    "entry_decision_id",
]

ENTRY_COLUMNS = [
    "entry_decision_id",
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "entry_time_seconds",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "atr",
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "momentum_quality",
    "momentum_delta_last3",
    "momentum_slope_last3",
    "adverse_session_velocity",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
    "green_ticks",
]

# The step is both the display precision and the smallest boundary perturbation.
# All ranges below therefore have operationally simple, rounded endpoints.
METRIC_STEPS = {
    "entry_atr_slope_num": 0.005,
    "entry_ema_gap_signed_num": 0.025,
    "seconds_since_last_entry": 5.0,
    "entry_time_seconds": 300.0,
    "adverse_recent_velocity": 2.0,
    "adverse_points_recent_high": 0.25,
    "adverse_points_session_high": 2.5,
    "atr": 0.01,
    "atr_delta_last3": 0.005,
    "atr_delta_last5": 0.005,
    "atr_pct_change_last3": 0.01,
    "ema_fast_slope_points": 0.02,
    "ema_slow_slope_points": 0.02,
    "ema_gap_slope_points": 0.02,
    "ema_gap_delta_last3": 0.05,
    "ema_gap_delta_last5": 0.05,
    "momentum_quality": 5.0,
    "momentum_delta_last3": 10.0,
    "momentum_slope_last3": 5.0,
    "adverse_session_velocity": 2.0,
    "adverse_per_minute_last10": 0.5,
    "adverse_per_trade_last5": 0.25,
    "green_ticks": 1.0,
}


def as_bool(series: pd.Series) -> pd.Series:
    if pd.api.types.is_bool_dtype(series):
        return series.fillna(False).astype(bool)
    numeric = pd.to_numeric(series, errors="coerce")
    mapped = series.astype(str).str.strip().str.lower().map(
        {"true": True, "false": False, "yes": True, "no": False}
    )
    return mapped.fillna(numeric.fillna(0).ne(0)).astype(bool)


def profit_factor(values: np.ndarray) -> float:
    gains = float(values[values > 0].sum())
    losses = float(-values[values < 0].sum())
    return gains / losses if losses else float("inf")


positions = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POSITION_COLUMNS)
entries = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLUMNS)
df = positions.merge(entries, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")
df["native_large"] = as_bool(df.large_adverse)
df["is_bsl"] = df.terminal_class.fillna("").astype(str).str.upper().eq("BSL")


def mask_for(metric: str, low: float, high: float) -> pd.Series:
    values = pd.to_numeric(df[metric], errors="coerce")
    return values.ge(low) & values.lt(high) & df.points.notna()


def summarize(mask: pd.Series) -> dict:
    d = df.loc[mask & df.points.notna()].copy()
    n = len(d)
    if n == 0:
        return {"n": 0}
    y = d.points.to_numpy(float)
    file_net = d.groupby("source_file", observed=True).points.sum()
    months = d.groupby("month", observed=True).points.agg(["size", "sum", "mean"])
    sides = d.groupby(d.side.fillna("MISSING"), observed=True).points.agg(
        ["size", "sum", "mean"]
    )
    known_side_nets = {
        side: float(sides.loc[side, "sum"]) if side in sides.index else 0.0
        for side in ("C", "P")
    }
    month_nets = {
        str(month): float(months.loc[month, "sum"]) if month in months.index else 0.0
        for month in (9, 10, 11)
    }
    month_avgs = {
        str(month): float(months.loc[month, "mean"]) if month in months.index else None
        for month in (9, 10, 11)
    }
    return {
        "n": int(n),
        "files": int(d.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "median": float(np.median(y)),
        "pf": float(profit_factor(y)),
        "win_pct": float((y > 0).mean() * 100),
        "skew": float(pd.Series(y).skew()),
        "bsl_n": int(d.is_bsl.sum()),
        "bsl_pct": float(d.is_bsl.mean() * 100),
        "native_large_n": int(d.native_large.sum()),
        "native_large_pct": float(d.native_large.mean() * 100),
        "loss_le_5_pct": float(d.points.le(-5).mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo_net": float(y.sum() - file_net.max()),
        "months_positive": int(sum(net > 0 for net in month_nets.values())),
        "month_nets": month_nets,
        "month_avgs": month_avgs,
        "side_nets": known_side_nets,
        "side_avgs": {
            side: float(sides.loc[side, "mean"]) if side in sides.index else None
            for side in ("C", "P")
        },
    }


baseline = summarize(df.points.notna())


def candidate_ranges(metric: str, step: float) -> list[tuple[float, float]]:
    values = pd.to_numeric(df[metric], errors="coerce").dropna()
    if values.nunique() < 4:
        return []
    quantiles = np.unique(np.quantile(values, np.linspace(0, 1, 201)))
    ranges: set[tuple[float, float]] = set()
    # 3%-9% windows leave ample room for one or two child filters.
    for width in range(6, 19, 2):
        for start in range(0, len(quantiles) - width):
            raw_low = float(quantiles[start])
            raw_high = float(quantiles[start + width])
            low = round(raw_low / step) * step
            high = round(raw_high / step) * step
            if high <= low:
                high = low + step
            ranges.add((round(low, 12), round(high, 12)))
    return sorted(ranges)


initial_by_metric: dict[str, list[dict]] = {}
for metric, step in METRIC_STEPS.items():
    rows = []
    for low, high in candidate_ranges(metric, step):
        mask = mask_for(metric, low, high)
        n = int(mask.sum())
        if n <= 300 or n > 1000:
            continue
        y = df.loc[mask, "points"].to_numpy(float)
        net = float(y.sum())
        pf = profit_factor(y)
        if net <= 0 or pf <= 1.0:
            continue
        stats = summarize(mask)
        # Broad discovery parents can have one weak month, but they must survive
        # removal of the best source file and work on both option sides.
        if stats["worst_loo_net"] <= 0:
            continue
        if stats["months_positive"] < 2:
            continue
        if stats["side_nets"]["C"] <= 0 or stats["side_nets"]["P"] <= 0:
            continue
        if stats["files"] < 45 or stats["positive_file_pct"] < 50:
            continue
        if stats["bsl_pct"] > baseline["bsl_pct"] * 1.5:
            continue
        if stats["native_large_pct"] > baseline["native_large_pct"] * 1.15:
            continue
        stats.update({"metric": metric, "low": low, "high": high, "step": step})
        risk_improvement = (
            0.45 * (baseline["bsl_pct"] - stats["bsl_pct"]) / baseline["bsl_pct"]
            + 0.55
            * (baseline["native_large_pct"] - stats["native_large_pct"])
            / baseline["native_large_pct"]
        )
        stats["pre_score"] = (
            stats["avg"]
            + 0.20 * math.log(max(stats["pf"], 1e-9))
            + 0.25 * risk_improvement
            + 0.08 * (stats["months_positive"] - 2)
            + 0.06 * math.log(stats["n"] / 300)
            + 0.004 * (stats["positive_file_pct"] - 50)
        )
        rows.append(stats)
    rows.sort(key=lambda row: row["pre_score"], reverse=True)
    initial_by_metric[metric] = rows[:12]


def robustness(metric: str, low: float, high: float, step: float) -> dict:
    width = high - low
    shift = max(step, round((width * 0.10) / step) * step)
    details = []
    for low_shift in (-shift, 0.0, shift):
        for high_shift in (-shift, 0.0, shift):
            p_low = round(low + low_shift, 12)
            p_high = round(high + high_shift, 12)
            if p_high <= p_low:
                continue
            stats = summarize(mask_for(metric, p_low, p_high))
            robust = (
                stats.get("net", 0) > 0
                and stats.get("pf", 0) > 1
                and stats.get("worst_loo_net", -1) > 0
                and stats.get("side_nets", {}).get("C", 0) > 0
                and stats.get("side_nets", {}).get("P", 0) > 0
                and stats.get("months_positive", 0) >= 2
            )
            details.append(
                {
                    "low": p_low,
                    "high": p_high,
                    "n": stats.get("n", 0),
                    "avg": stats.get("avg"),
                    "pf": stats.get("pf"),
                    "bsl_pct": stats.get("bsl_pct"),
                    "native_large_pct": stats.get("native_large_pct"),
                    "worst_loo_net": stats.get("worst_loo_net"),
                    "months_positive": stats.get("months_positive"),
                    "robust": robust,
                }
            )
    return {
        "shift": shift,
        "passing": int(sum(row["robust"] for row in details)),
        "total": int(len(details)),
        "min_avg": float(min(row["avg"] for row in details)),
        "min_pf": float(min(row["pf"] for row in details)),
        "max_bsl_pct": float(max(row["bsl_pct"] for row in details)),
        "max_native_large_pct": float(max(row["native_large_pct"] for row in details)),
        "details": details,
    }


best_by_metric = []
for metric, rows in initial_by_metric.items():
    rescored = []
    for row in rows[:6]:
        row = dict(row)
        row["robustness"] = robustness(metric, row["low"], row["high"], row["step"])
        row["score"] = (
            row["pre_score"]
            + 0.12 * row["robustness"]["passing"] / row["robustness"]["total"]
            + 0.08 * max(row["robustness"]["min_avg"], -0.5)
        )
        rescored.append(row)
    rescored.sort(key=lambda row: row["score"], reverse=True)
    robust_rows = [row for row in rescored if row["robustness"]["passing"] >= 6]
    if robust_rows:
        best_by_metric.append(robust_rows[0])


best_by_metric.sort(key=lambda row: row["score"], reverse=True)

output = {
    "definition": {
        "range": "half-open [low, high)",
        "sample": "N > 300 and N <= 1000",
        "large_loss": "native AllPositions.large_adverse field",
        "robustness": "nine low/high perturbations by one rounded step or 10% of width",
    },
    "baseline": baseline,
    "ranked": best_by_metric,
}

Path(".codex_parent_analysis/broad_parent_scan.json").write_text(
    json.dumps(output, indent=2, allow_nan=True), encoding="utf-8"
)

columns = [
    "metric",
    "low",
    "high",
    "n",
    "files",
    "net",
    "avg",
    "pf",
    "bsl_pct",
    "native_large_pct",
    "positive_file_pct",
    "worst_loo_net",
    "months_positive",
    "score",
]
print("BASELINE")
print(json.dumps(baseline, indent=2, allow_nan=True))
print("\nRANKED")
print(pd.DataFrame(best_by_metric)[columns].head(20).to_string(index=False))
print("\nMONTH/SIDE/ROBUSTNESS")
for i, row in enumerate(best_by_metric[:20], start=1):
    print(
        f"{i:2d}. {row['metric']} [{row['low']}, {row['high']}) "
        f"months={row['month_nets']} sides={row['side_nets']} "
        f"robust={row['robustness']['passing']}/{row['robustness']['total']} "
        f"min_avg={row['robustness']['min_avg']:.3f}"
    )
