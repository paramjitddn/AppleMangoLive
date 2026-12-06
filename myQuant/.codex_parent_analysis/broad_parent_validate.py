from pathlib import Path
import json

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

POS = [
    "source_file",
    "entry_time",
    "side",
    "terminal_class",
    "large_adverse",
    "term_signed_points_used",
    "entry_decision_id",
]

ENT = [
    "entry_decision_id",
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "adverse_per_minute_last10",
    "adverse_per_trade_last5",
    "adverse_points_session_high",
    "atr",
    "atr_delta_last3",
    "atr_delta_last5",
    "atr_pct_change_last3",
    "ema_fast_slope_points",
    "ema_slow_slope_points",
    "ema_gap_slope_points",
    "ema_gap_delta_last5",
]

CANDIDATES = {
    "EMA gap level": ("entry_ema_gap_signed_num", 0.325, 0.475),
    "Slow EMA slope": ("ema_slow_slope_points", 0.50, 0.90),
    "ATR expansion L3": ("atr_delta_last3", 0.185, 0.250),
    "ATR slope": ("entry_atr_slope_num", 0.060, 0.085),
    "ATR contraction L5": ("atr_delta_last5", -0.170, -0.135),
    "Adverse/minute": ("adverse_per_minute_last10", -21.0, -19.0),
    "Fast EMA slope": ("ema_fast_slope_points", 0.24, 0.28),
    "ATR percent expansion": ("atr_pct_change_last3", 32.0, 39.0),
    "Session adverse high": ("adverse_points_session_high", 32.5, 37.5),
    "EMA gap acceleration L5": ("ema_gap_delta_last5", 0.45, 0.60),
    "Adverse/trade": ("adverse_per_trade_last5", 1.75, 2.25),
    "EMA gap slope": ("ema_gap_slope_points", 0.14, 0.20),
    "ATR level": ("atr", 0.37, 0.42),
    "Entry spacing": ("seconds_since_last_entry", 60.0, 70.0),
}

STEPS = {
    "EMA gap level": 0.025,
    "Slow EMA slope": 0.02,
    "ATR expansion L3": 0.005,
    "ATR slope": 0.005,
    "ATR contraction L5": 0.005,
    "Adverse/minute": 0.5,
    "Fast EMA slope": 0.02,
    "ATR percent expansion": 0.5,
    "Session adverse high": 2.5,
    "EMA gap acceleration L5": 0.05,
    "Adverse/trade": 0.25,
    "EMA gap slope": 0.02,
    "ATR level": 0.01,
    "Entry spacing": 5.0,
}


positions = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POS)
entries = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENT)
df = positions.merge(entries, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")
df["bsl"] = df.terminal_class.fillna("").astype(str).str.upper().eq("BSL")
df["large"] = (
    df.large_adverse.astype(str).str.strip().str.lower().isin(["true", "1", "yes"])
)


def between(metric, low, high):
    x = pd.to_numeric(df[metric], errors="coerce")
    return x.ge(low) & x.lt(high) & df.points.notna()


def pf(y):
    gains = y[y > 0].sum()
    losses = -y[y < 0].sum()
    return float(gains / losses) if losses else float("inf")


def stats(mask):
    d = df.loc[mask].copy()
    y = d.points.to_numpy(float)
    file_net = d.groupby("source_file").points.sum()
    month = d.groupby("month").points.agg(["size", "sum", "mean"])
    side = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "n": int(len(d)),
        "files": int(d.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "pf": pf(y),
        "bsl_pct": float(d.bsl.mean() * 100),
        "large_pct": float(d.large.mean() * 100),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo": float(y.sum() - file_net.max()),
        "months": {
            str(int(key)): {
                "n": int(row["size"]),
                "net": float(row["sum"]),
                "avg": float(row["mean"]),
            }
            for key, row in month.iterrows()
        },
        "sides": {
            str(key): {
                "n": int(row["size"]),
                "net": float(row["sum"]),
                "avg": float(row["mean"]),
            }
            for key, row in side.iterrows()
        },
    }


masks = {
    name: between(metric, low, high)
    for name, (metric, low, high) in CANDIDATES.items()
}
results = {}
for name, (metric, low, high) in CANDIDATES.items():
    result = {"metric": metric, "low": low, "high": high, **stats(masks[name])}
    step = STEPS[name]
    width = high - low
    shift = max(step, round(width * 0.10 / step) * step)
    perturbations = []
    for dl in (-shift, 0.0, shift):
        for dh in (-shift, 0.0, shift):
            plow = low + dl
            phigh = high + dh
            if phigh <= plow:
                continue
            pstats = stats(between(metric, plow, phigh))
            passing = (
                pstats["net"] > 0
                and pstats["pf"] > 1
                and pstats["worst_loo"] > 0
                and pstats["sides"].get("C", {}).get("net", 0) > 0
                and pstats["sides"].get("P", {}).get("net", 0) > 0
                and sum(row["net"] > 0 for row in pstats["months"].values()) >= 2
            )
            perturbations.append({"low": plow, "high": phigh, "passing": passing, **pstats})
    result["robustness"] = {
        "shift": shift,
        "passing": int(sum(row["passing"] for row in perturbations)),
        "total": len(perturbations),
        "min_avg": float(min(row["avg"] for row in perturbations)),
        "min_pf": float(min(row["pf"] for row in perturbations)),
        "details": perturbations,
    }
    results[name] = result

overlap = []
names = list(CANDIDATES)
for i, left in enumerate(names):
    for right in names[i + 1 :]:
        inter = int((masks[left] & masks[right]).sum())
        smaller = min(int(masks[left].sum()), int(masks[right].sum()))
        overlap.append(
            {
                "left": left,
                "right": right,
                "intersection": inter,
                "pct_smaller": float(inter / smaller * 100) if smaller else 0.0,
            }
        )
overlap.sort(key=lambda row: row["pct_smaller"], reverse=True)

Path(".codex_parent_analysis/broad_parent_validate.json").write_text(
    json.dumps({"candidates": results, "overlap": overlap}, indent=2), encoding="utf-8"
)

for name, result in results.items():
    print(
        f"{name}|{result['metric']}|[{result['low']},{result['high']})|"
        f"N={result['n']}|Net={result['net']:.2f}|Avg={result['avg']:.3f}|"
        f"PF={result['pf']:.3f}|BSL={result['bsl_pct']:.2f}|Large={result['large_pct']:.2f}|"
        f"PosFiles={result['positive_file_pct']:.1f}|LOO={result['worst_loo']:.2f}|"
        f"Robust={result['robustness']['passing']}/{result['robustness']['total']}|"
        f"MinAvg={result['robustness']['min_avg']:.3f}|"
        f"Months={result['months']}|Sides={result['sides']}"
    )
print("TOP OVERLAP")
for row in overlap[:20]:
    print(row)
