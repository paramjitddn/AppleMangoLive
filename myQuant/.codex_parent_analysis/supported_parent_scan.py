from pathlib import Path
import json
import math

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx"
)

COLS = [
    "source_file",
    "entry_time",
    "side",
    "terminal_class",
    "term_signed_points_used",
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "atr",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
]

df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=COLS)
df["entry_time"] = pd.to_datetime(df.entry_time, errors="coerce")
df["entry_time_seconds"] = (
    df.entry_time.dt.hour * 3600
    + df.entry_time.dt.minute * 60
    + df.entry_time.dt.second
)
df["month"] = df.entry_time.dt.month
df["points"] = pd.to_numeric(df.term_signed_points_used, errors="coerce")

METRICS = [
    "entry_atr_slope_num",
    "entry_ema_gap_signed_num",
    "seconds_since_last_entry",
    "atr",
    "adverse_recent_velocity",
    "adverse_points_recent_high",
    "adverse_points_session_high",
    "entry_time_seconds",
]


def stats(mask):
    d = df.loc[mask & df.points.notna()]
    y = d.points.to_numpy(float)
    if len(y) == 0:
        return None
    gains = y[y > 0].sum()
    losses = -y[y < 0].sum()
    file_net = d.groupby("source_file").points.sum()
    month_net = d.groupby("month").points.sum().to_dict()
    side_net = d.groupby(d.side.fillna("MISSING")).points.sum().to_dict()
    return {
        "n": int(len(d)),
        "files": int(d.source_file.nunique()),
        "net": float(y.sum()),
        "avg": float(y.mean()),
        "pf": float(gains / losses) if losses else float("inf"),
        "skew": float(pd.Series(y).skew()),
        "positive_file_pct": float((file_net > 0).mean() * 100),
        "worst_loo": float(y.sum() - file_net.max()),
        "month_net": {str(int(k)): float(v) for k, v in month_net.items()},
        "side_net": {str(k): float(v) for k, v in side_net.items()},
    }


output = {}
for metric in METRICS:
    x = pd.to_numeric(df[metric], errors="coerce")
    valid = x.notna() & df.points.notna()
    values = x[valid]
    edges = np.unique(np.quantile(values, np.linspace(0, 1, 101)))
    candidates = []
    for width in [1, 2, 3, 4, 5, 7, 10, 15]:
        for i in range(len(edges) - width):
            low, high = float(edges[i]), float(edges[i + width])
            mask = valid & x.ge(low) & x.lt(high)
            n = int(mask.sum())
            if n < 60 or n > 700:
                continue
            row = stats(mask)
            if row is None or row["avg"] < 0.25 or row["pf"] < 1.15 or row["worst_loo"] <= 0:
                continue
            if any(row["month_net"].get(str(m), 0) <= 0 for m in (9, 10, 11)):
                continue
            if row["side_net"].get("C", 0) <= 0 or row["side_net"].get("P", 0) <= 0:
                continue
            row.update({"metric": metric, "low": low, "high": high})
            row["score"] = (
                row["avg"]
                + 0.10 * math.log(max(row["pf"], 1e-6))
                + 0.05 * max(row["skew"], -1)
                + 0.03 * math.log1p(row["n"])
            )
            candidates.append(row)
    candidates.sort(key=lambda row: (row["score"], row["n"]), reverse=True)
    kept = []
    for candidate in candidates:
        if any(
            abs(candidate["low"] - prior["low"]) < 1e-12
            and abs(candidate["high"] - prior["high"]) < 1e-12
            for prior in kept
        ):
            continue
        kept.append(candidate)
        if len(kept) == 12:
            break
    output[metric] = kept

Path(".codex_parent_analysis/supported_parent_scan.json").write_text(
    json.dumps(output, indent=2, allow_nan=True), encoding="utf-8"
)

for metric, rows in output.items():
    print(f"\n=== {metric} ===")
    if not rows:
        print("none")
        continue
    print(
        pd.DataFrame(rows)[
            ["low", "high", "n", "files", "net", "avg", "pf", "skew", "positive_file_pct", "worst_loo", "score"]
        ].head(8).to_string(index=False)
    )
