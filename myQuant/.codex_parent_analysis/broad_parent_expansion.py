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
    "large_adverse",
    "term_signed_points_used",
    "entry_decision_id",
    "seconds_since_last_entry",
    "atr",
    "atr_delta_last5",
    "ema_fast_slope_points",
    "adverse_recent_velocity",
    "adverse_points_session_high",
    "adverse_per_minute_last10",
]

ENTRY_COLUMNS = ["entry_decision_id", "ema_gap_delta_last5"]


df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POSITION_COLUMNS)
entry = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLUMNS)
df = df.merge(entry, on="entry_decision_id", how="left", validate="one_to_one")
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")


FAMILIES = {
    "P1 Recent velocity": {
        "metric": "adverse_recent_velocity",
        "original": [-24.0, -22.0],
        "lows": [-32.0, -30.0, -28.0, -26.0, -25.0, -24.0],
        "highs": [-22.0, -21.0, -20.0, -18.0, -16.0, -14.0, -12.0],
    },
    "P2 Fast EMA slope": {
        "metric": "ema_fast_slope_points",
        "original": [0.24, 0.28],
        "lows": [0.10, 0.15, 0.18, 0.20, 0.22, 0.24],
        "highs": [0.28, 0.30, 0.32, 0.35, 0.40, 0.50],
    },
    "P3 Entry spacing": {
        "metric": "seconds_since_last_entry",
        "original": [65.0, 73.0],
        "lows": [30.0, 45.0, 50.0, 55.0, 60.0, 62.0, 64.0, 65.0],
        "highs": [73.0, 75.0, 78.0, 80.0, 90.0, 120.0, 180.0, 300.0],
    },
    "P4 EMA gap acceleration": {
        "metric": "ema_gap_delta_last5",
        "original": [0.45, 0.47],
        "lows": [0.00, 0.10, 0.20, 0.30, 0.35, 0.40, 0.42, 0.44, 0.45],
        "highs": [0.47, 0.48, 0.50, 0.55, 0.60, 0.70, 0.80, 1.00],
    },
    "P5 ATR level": {
        "metric": "atr",
        "original": [0.374, 0.380],
        "lows": [0.20, 0.25, 0.30, 0.33, 0.35, 0.36, 0.37, 0.374],
        "highs": [0.380, 0.385, 0.390, 0.400, 0.420, 0.450, 0.500, 0.600],
    },
    "P6 Session adverse high": {
        "metric": "adverse_points_session_high",
        "original": [1.5, 2.4],
        "lows": [0.0, 0.5, 1.0, 1.25, 1.5],
        "highs": [2.4, 2.5, 3.0, 4.0, 5.0, 7.5, 10.0, 15.0, 20.0, 30.0, 50.0],
    },
    "P7 ATR contraction": {
        "metric": "atr_delta_last5",
        "original": [-0.007, -0.004],
        "lows": [-0.050, -0.030, -0.020, -0.015, -0.012, -0.010, -0.009, -0.008, -0.007],
        "highs": [-0.004, -0.003, -0.002, -0.001, 0.000, 0.005, 0.010, 0.020],
    },
    "P8 Adverse per minute": {
        "metric": "adverse_per_minute_last10",
        "original": [-20.75, -20.0],
        "lows": [-40.0, -35.0, -30.0, -25.0, -22.5, -21.0, -20.75],
        "highs": [-20.0, -19.0, -18.0, -17.5, -15.0, -12.5, -10.0, -5.0, 0.0],
    },
}


def profit_factor(values):
    gains = values[values > 0].sum()
    losses = -values[values < 0].sum()
    return float(gains / losses) if losses else float("inf")


def summarize(metric, low, high):
    x = pd.to_numeric(df[metric], errors="coerce")
    d = df.loc[x.ge(low) & x.lt(high) & df.points.notna()].copy()
    y = d.points.to_numpy(float)
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    file_net = d.groupby("source_file").points.sum()
    months = d.groupby("month").points.agg(["size", "sum", "mean"])
    sides = d.groupby(d.side.fillna("MISSING")).points.agg(["size", "sum", "mean"])
    return {
        "low": float(low),
        "high": float(high),
        "n": int(len(d)),
        "files": int(d.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "pf": profit_factor(y),
        "skew": float(pd.Series(y).skew()),
        "win_pct": float((y > 0).mean() * 100),
        "bsl_n": int(terminal.eq("BSL").sum()),
        "bsl_pct": float(terminal.eq("BSL").mean() * 100),
        "large_n": int(d.large_adverse.fillna(False).astype(bool).sum()),
        "large_pct": float(d.large_adverse.fillna(False).astype(bool).mean() * 100),
        "loss5_pct": float((d.points <= -5).mean() * 100),
        "worst": float(d.points.min()),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo_net": float(y.sum() - file_net.max()),
        "month": {
            str(int(key)): {
                "n": int(row["size"]),
                "net": float(row["sum"]),
                "avg": float(row["mean"]),
            }
            for key, row in months.iterrows()
        },
        "side": {
            str(key): {
                "n": int(row["size"]),
                "net": float(row["sum"]),
                "avg": float(row["mean"]),
            }
            for key, row in sides.iterrows()
        },
    }


baseline_terminal = df.terminal_class.fillna("").astype(str).str.upper()
BASELINE = {
    "n": int(df.points.notna().sum()),
    "avg": float(df.points.mean()),
    "pf": profit_factor(df.points.dropna().to_numpy(float)),
    "bsl_pct": float(baseline_terminal.eq("BSL").mean() * 100),
    "large_pct": float(df.large_adverse.fillna(False).astype(bool).mean() * 100),
    "loss5_pct": float((df.points <= -5).mean() * 100),
}


results = {}
for name, spec in FAMILIES.items():
    rows = []
    for low in spec["lows"]:
        for high in spec["highs"]:
            if low > spec["original"][0] or high < spec["original"][1]:
                continue
            if high <= low:
                continue
            rows.append(summarize(spec["metric"], low, high))
    rows.sort(key=lambda row: (row["n"], row["avg"]), reverse=True)
    viable = [
        row
        for row in rows
        if row["n"] >= 300
        and row["avg"] > 0
        and row["pf"] > 1
        and row["bsl_pct"] <= BASELINE["bsl_pct"] * 1.15
        and row["large_pct"] <= BASELINE["large_pct"] * 1.10
    ]
    strict = [
        row
        for row in viable
        if row["avg"] >= 0.15
        and row["pf"] >= 1.08
        and row["bsl_pct"] <= BASELINE["bsl_pct"]
        and row["large_pct"] <= BASELINE["large_pct"]
        and sum(v["net"] > 0 for v in row["month"].values()) >= 2
    ]
    results[name] = {
        "metric": spec["metric"],
        "original": spec["original"],
        "all": rows,
        "viable": viable,
        "strict": strict,
    }


Path(".codex_parent_analysis/broad_parent_expansion.json").write_text(
    json.dumps({"baseline": BASELINE, "families": results}, indent=2, allow_nan=True),
    encoding="utf-8",
)


print("BASELINE", json.dumps(BASELINE, indent=2))
for name, family in results.items():
    print(f"\n{name} | {family['metric']} | viable={len(family['viable'])} strict={len(family['strict'])}")
    rows = family["viable"][:12]
    if not rows:
        above_300 = [r for r in family["all"] if r["n"] >= 300]
        rows = sorted(above_300, key=lambda r: (r["avg"], r["n"]), reverse=True)[:8]
    table = []
    for row in rows:
        table.append({
            "range": f"[{row['low']},{row['high']})",
            "n": row["n"],
            "net": round(row["net"], 2),
            "avg": round(row["avg"], 4),
            "pf": round(row["pf"], 3),
            "bsl": round(row["bsl_pct"], 2),
            "large": round(row["large_pct"], 2),
            "loss5": round(row["loss5_pct"], 2),
            "months": "/".join(f"{m['net']:.1f}" for m in row["month"].values()),
            "sides": "/".join(f"{s['net']:.1f}" for s in row["side"].values()),
        })
    print(pd.DataFrame(table).to_string(index=False))
    if family["strict"]:
        strict_table = []
        for row in family["strict"]:
            strict_table.append({
                "range": f"[{row['low']},{row['high']})",
                "n": row["n"],
                "net": round(row["net"], 2),
                "avg": round(row["avg"], 4),
                "pf": round(row["pf"], 3),
                "bsl": round(row["bsl_pct"], 2),
                "large": round(row["large_pct"], 2),
                "loss5": round(row["loss5_pct"], 2),
                "months": "/".join(f"{m['net']:.1f}" for m in row["month"].values()),
                "sides": "/".join(f"{s['net']:.1f}" for s in row["side"].values()),
            })
        print("STRICT")
        print(pd.DataFrame(strict_table).to_string(index=False))
