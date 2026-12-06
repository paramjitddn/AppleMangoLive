from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS_COLS = [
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
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "momentum_quality",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "adverse_session_velocity",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
]

ENTRY_COLS = [
    "entry_decision_id",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "momentum_slope_last3",
    "green_ticks",
]

METRICS = [
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "atr",
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "ema_gap_delta_last3",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "momentum_slope_last3",
    "momentum_quality",
    "green_ticks",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "adverse_session_velocity",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
    "entry_time_seconds",
]


def load() -> pd.DataFrame:
    d = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS_COLS)
    e = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLS)
    d = d.merge(e, on="entry_decision_id", how="left", validate="one_to_one")
    d["entry_time"] = pd.to_datetime(d.entry_time, errors="coerce")
    d["entry_time_seconds"] = (
        d.entry_time.dt.hour * 3600
        + d.entry_time.dt.minute * 60
        + d.entry_time.dt.second
    )
    d["month"] = d.entry_time.dt.to_period("M").astype(str)
    d["points"] = pd.to_numeric(d.term_signed_points_used, errors="coerce")
    for metric in METRICS:
        d[metric] = pd.to_numeric(d[metric], errors="coerce")
    return d


def pf(y: np.ndarray) -> float:
    gain = y[y > 0].sum()
    loss = -y[y < 0].sum()
    return float(gain / loss) if loss else float("inf")


def stats(d: pd.DataFrame, mask: pd.Series) -> dict[str, float]:
    z = d.loc[mask & d.points.notna()].copy()
    y = z.points.to_numpy(float)
    if not len(y):
        return {"n": 0}
    term = z.terminal_class.fillna("").astype(str).str.upper()
    bsl = term.eq("BSL")
    loss5 = z.points.le(-5)
    large = term.isin(["BSL", "CTS1-H", "CTS2-H"]) | loss5
    file_net = z.groupby("source_file").points.sum()
    month = z.groupby("month").points.agg(["size", "sum", "mean"])
    known = z[z.side.isin(["C", "P"])].groupby("side").points.agg(["size", "sum", "mean"])
    return {
        "n": int(len(z)),
        "files": int(z.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "pf": pf(y),
        "skew": float(pd.Series(y).skew()),
        "bsl_pct": float(bsl.mean() * 100),
        "large_pct": float(large.mean() * 100),
        "loss5_pct": float(loss5.mean() * 100),
        "worst_loo": float(y.sum() - file_net.max()),
        "positive_months": int((month["sum"] > 0).sum()),
        "months": int(len(month)),
        "min_month_avg": float(month["mean"].min()),
        "c_avg": float(known.loc["C", "mean"]) if "C" in known.index else np.nan,
        "p_avg": float(known.loc["P", "mean"]) if "P" in known.index else np.nan,
    }


def mask_between(d: pd.DataFrame, metric: str, low: float, high: float) -> pd.Series:
    return d[metric].ge(low) & d[metric].lt(high)


def quantile_parent_scan(d: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict] = []
    quantiles = np.linspace(0, 1, 51)
    widths = [2, 3, 4, 5, 6, 8, 10]  # 4%-20% of covered rows
    for metric in METRICS:
        x = d[metric].dropna()
        if x.nunique() < 20:
            continue
        edges = np.asarray(x.quantile(quantiles), float)
        for width in widths:
            for i in range(0, len(edges) - width):
                low, high = edges[i], edges[i + width]
                if not np.isfinite(low) or not np.isfinite(high) or high <= low:
                    continue
                s = stats(d, mask_between(d, metric, low, np.nextafter(high, np.inf)))
                if not 300 <= s["n"] <= 1800:
                    continue
                if s["net"] <= 0 or s["worst_loo"] <= 0:
                    continue
                rows.append({"metric": metric, "low": low, "high": high, **s})
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    out["risk_ratio"] = (out.bsl_pct / BASELINE["bsl_pct"] + out.large_pct / BASELINE["large_pct"] + out.loss5_pct / BASELINE["loss5_pct"]) / 3
    out["score"] = (
        out.avg
        + 0.20 * np.log(out.pf)
        + 0.10 * (1 - out.risk_ratio)
        + 0.02 * np.log(out.n)
        + 0.10 * (out.positive_months / out.months)
    )
    # De-duplicate heavily overlapping quantile windows within each metric.
    kept: list[int] = []
    for metric, group in out.sort_values("score", ascending=False).groupby("metric", sort=False):
        selected: list[tuple[float, float]] = []
        for idx, row in group.iterrows():
            overlap = False
            for low, high in selected:
                inter = max(0.0, min(row.high, high) - max(row.low, low))
                smaller = min(row.high - row.low, high - low)
                if smaller > 0 and inter / smaller > 0.70:
                    overlap = True
                    break
            if not overlap:
                kept.append(idx)
                selected.append((row.low, row.high))
            if len(selected) >= 3:
                break
    return out.loc[kept].sort_values("score", ascending=False)


def equal_count_bins(values: pd.Series, bins: int = 6) -> list[tuple[float, float]]:
    x = values.dropna().astype(float)
    if x.nunique() < 2:
        return []
    if x.nunique() <= 15:
        # Greedily combine adjacent discrete states into roughly equal-count groups.
        counts = x.value_counts().sort_index()
        target = len(x) / bins
        groups: list[list[float]] = []
        current: list[float] = []
        current_n = 0
        for value, count in counts.items():
            if current and current_n >= target and len(groups) < bins - 1:
                groups.append(current)
                current = []
                current_n = 0
            current.append(float(value))
            current_n += int(count)
        if current:
            groups.append(current)
        return [(g[0], np.nextafter(g[-1], np.inf)) for g in groups]
    edges = np.unique(np.asarray(x.quantile(np.linspace(0, 1, bins + 1)), float))
    if len(edges) < 2:
        return []
    edges[-1] = np.nextafter(edges[-1], np.inf)
    return list(zip(edges[:-1], edges[1:]))


def child_capacity(d: pd.DataFrame, metric: str, low: float, high: float) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    pmask = mask_between(d, metric, low, np.nextafter(high, np.inf))
    parent = stats(d, pmask)
    child_rows: list[dict] = []
    axis_rows: list[dict] = []
    for axis in METRICS:
        if axis == metric:
            continue
        siblings: list[dict] = []
        for b_low, b_high in equal_count_bins(d.loc[pmask, axis], bins=6):
            s = stats(d, pmask & mask_between(d, axis, b_low, b_high))
            if s["n"] < 40:
                continue
            s.update({"axis": axis, "low": b_low, "high": b_high})
            s["expectancy"] = bool(s["avg"] > 0 and s["pf"] > 1 and s["worst_loo"] > 0)
            s["risk_better_baseline"] = bool(
                s["bsl_pct"] <= BASELINE["bsl_pct"]
                and s["large_pct"] <= BASELINE["large_pct"]
                and s["loss5_pct"] <= BASELINE["loss5_pct"]
            )
            s["risk_better_parent"] = bool(
                s["bsl_pct"] <= parent["bsl_pct"]
                and s["large_pct"] <= parent["large_pct"]
                and s["loss5_pct"] <= parent["loss5_pct"]
            )
            s["promising"] = bool(
                s["avg"] >= 0.20
                and s["pf"] >= 1.10
                and s["worst_loo"] > 0
                and s["bsl_pct"] <= BASELINE["bsl_pct"]
                and s["large_pct"] <= BASELINE["large_pct"]
            )
            s["positive_skew"] = bool(s["skew"] > 0)
            siblings.append(s)
            child_rows.append(s)
        if siblings:
            ss = pd.DataFrame(siblings)
            axis_rows.append(
                {
                    "axis": axis,
                    "bins": len(ss),
                    "positive_bins": int(ss.expectancy.sum()),
                    "promising_bins": int(ss.promising.sum()),
                    "risk_better_bins": int(ss.risk_better_baseline.sum()),
                    "positive_skew_bins": int(ss.positive_skew.sum()),
                    "best_avg": float(ss.avg.max()),
                    "best_skew": float(ss["skew"].max()),
                }
            )
    children = pd.DataFrame(child_rows)
    axes = pd.DataFrame(axis_rows)

    # Is the headline edge a plateau or a narrow spike within the parent metric?
    self_rows: list[dict] = []
    for b_low, b_high in equal_count_bins(d.loc[pmask, metric], bins=6):
        s = stats(d, pmask & mask_between(d, metric, b_low, b_high))
        if s["n"]:
            self_rows.append({"low": b_low, "high": b_high, **s})
    self_bins = pd.DataFrame(self_rows)
    concentration = {
        "self_positive_bins": int((self_bins.net > 0).sum()),
        "self_bins": int(len(self_bins)),
        "best_self_net_share": float(self_bins.net.max() / parent["net"]) if parent["net"] > 0 else np.nan,
        "net_without_best": float(parent["net"] - self_bins.net.max()),
        "self_min_avg": float(self_bins.avg.min()),
        "self_max_avg": float(self_bins.avg.max()),
    }
    return children, axes, concentration


if __name__ == "__main__":
    DATA = load()
    BASELINE = stats(DATA, pd.Series(True, index=DATA.index))
    print("BASELINE", BASELINE)
    if "--scan" in sys.argv:
        scan = quantile_parent_scan(DATA)
        cols = [
            "metric", "low", "high", "n", "net", "avg", "pf", "skew",
            "bsl_pct", "large_pct", "loss5_pct", "positive_months", "min_month_avg",
            "c_avg", "p_avg", "risk_ratio", "score",
        ]
        print("\nTOP QUANTILE PARENTS")
        print(scan[cols].head(50).to_string(index=False))

    # Candidate definitions selected from the scan, rounded to implementable intervals.
    candidates = {
        "Adverse per minute plateau": ("adverse_per_minute_last10", -22.0, -19.0),
        "Positive ATR-slope pocket": ("entry_atr_slope_num", 0.058, 0.09),
        "Negative ATR-slope pocket": ("entry_atr_slope_num", -0.0175, -0.015),
        "Signed EMA-gap pocket": ("entry_ema_gap_signed_num", 0.40, 0.50),
        "Entry-spacing pocket": ("seconds_since_last_entry", 65.0, 75.0),
        "Recent velocity pocket": ("adverse_recent_velocity", -24.0, -21.0),
        "Recent adverse-high pocket": ("adverse_points_recent_high", 10.0, 13.25),
        "Low session-high pocket": ("adverse_points_session_high", 1.5, 4.0),
        "Zero session-high pocket": ("adverse_points_session_high", 0.0, 0.70),
        "High session-high pocket": ("adverse_points_session_high", 64.50, 70.25),
        "Morning clock pocket": ("entry_time_seconds", 36540.0, 37320.0),
        "ATR contraction broad": ("atr_delta_last5", -0.012, 0.000),
        "EMA gap acceleration broad": ("ema_gap_delta_last5", 0.42, 0.50),
    }
    print("\nROUNDED CANDIDATE CAPACITY")
    summaries: list[dict] = []
    all_children: list[pd.DataFrame] = []
    for name, (metric, low, high) in candidates.items():
        parent = stats(DATA, mask_between(DATA, metric, low, high))
        children, axes, concentration = child_capacity(DATA, metric, low, high)
        if children.empty:
            continue
        summaries.append(
            {
                "name": name,
                "metric": metric,
                "low": low,
                "high": high,
                **parent,
                "promising_children": int(children.promising.sum()),
                "promising_axes": int((axes.promising_bins > 0).sum()),
                "multi_promising_axes": int((axes.promising_bins >= 2).sum()),
                "positive_children": int(children.expectancy.sum()),
                "positive_skew_children": int((children.expectancy & children.positive_skew).sum()),
                **concentration,
            }
        )
        cc = children[children.promising].copy()
        cc["parent"] = name
        all_children.append(cc)
        print(f"\n### {name} {metric}[{low},{high})")
        print("PARENT", parent)
        print("CONCENTRATION", concentration)
        print("BEST AXES")
        print(axes.sort_values(["promising_bins", "positive_bins", "best_avg"], ascending=False).head(8).to_string(index=False))
        best_cols = ["axis", "low", "high", "n", "avg", "pf", "skew", "bsl_pct", "large_pct", "loss5_pct", "worst_loo"]
        print("BEST CHILDREN")
        print(children[children.promising].sort_values(["skew", "avg"], ascending=False)[best_cols].head(12).to_string(index=False))

    summary = pd.DataFrame(summaries)
    summary.to_json(
        ".codex_parent_analysis/broad_parent_capacity_summary.json",
        orient="records",
        indent=2,
    )
    print("\nCANDIDATE SUMMARY")
    out_cols = [
        "name", "n", "net", "avg", "pf", "skew", "bsl_pct", "large_pct", "loss5_pct",
        "positive_months", "min_month_avg", "c_avg", "p_avg", "promising_children",
        "promising_axes", "multi_promising_axes", "positive_children", "positive_skew_children",
        "self_positive_bins", "self_bins", "best_self_net_share", "net_without_best",
    ]
    print(summary[out_cols].sort_values(["multi_promising_axes", "promising_children", "avg"], ascending=False).to_string(index=False))

    if all_children:
        child_out = pd.concat(all_children, ignore_index=True)
        child_out.to_json(
            ".codex_parent_analysis/broad_parent_capacity_children.json",
            orient="records",
            indent=2,
        )
        print("\nALL TOP PROMISING CHILDREN")
        cols = ["parent", "axis", "low", "high", "n", "net", "avg", "pf", "skew", "bsl_pct", "large_pct", "loss5_pct", "worst_loo"]
        print(child_out.sort_values(["positive_skew", "avg", "n"], ascending=False)[cols].head(100).to_string(index=False))
