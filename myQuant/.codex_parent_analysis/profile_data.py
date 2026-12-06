from pathlib import Path
import json
import numpy as np
import pandas as pd

RAW = Path(r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase\forward_test_raw_20260719_221746.xlsx")

cols = [
    "code", "side", "source_file", "position_id", "entry_time", "terminal_class",
    "position_net_pnl", "term_signed_points_used", "is_first_entry", "seconds_since_last_entry",
    "entry_atr_slope_num", "entry_ema_gap_signed_num", "adverse_recent_velocity",
    "adverse_points_recent_high", "adverse_points_session_high", "atr", "time_band",
    "atr_delta_last3", "atr_delta_last5", "atr_pct_change_last3", "ema_fast", "ema_slow",
    "ema_fast_slope_points", "ema_slow_slope_points", "ema_gap_slope_points",
    "momentum_quality", "adverse_session_velocity", "adverse_per_minute_last10",
    "adverse_per_trade_last5", "market_features_updated",
]
df = pd.read_excel(RAW, sheet_name="AllPositions", usecols=cols)
df["entry_time"] = pd.to_datetime(df["entry_time"], errors="coerce")
df["month"] = df["entry_time"].dt.to_period("M").astype(str)
df["day"] = df["entry_time"].dt.date.astype(str)
y = pd.to_numeric(df["term_signed_points_used"], errors="coerce")

print(json.dumps({
    "rows": len(df),
    "points_non_missing": int(y.notna().sum()),
    "files": int(df.source_file.nunique()),
    "dates": [str(df.entry_time.min()), str(df.entry_time.max())],
    "months": df.groupby("month").size().to_dict(),
    "sides": df.side.fillna("<missing>").value_counts().to_dict(),
    "terminal_classes": df.terminal_class.fillna("<missing>").value_counts().to_dict(),
    "baseline": {
        "net_points": float(y.sum()),
        "avg_points": float(y.mean()),
        "median_points": float(y.median()),
        "win_rate_pct": float((y > 0).mean() * 100),
        "skew": float(y.skew()),
        "p10": float(y.quantile(.10)),
        "p90": float(y.quantile(.90)),
    },
}, indent=2))

metrics = [c for c in cols if c not in {
    "code", "side", "source_file", "position_id", "entry_time", "terminal_class",
    "position_net_pnl", "term_signed_points_used", "time_band", "market_features_updated",
}]
rows = []
for metric in metrics:
    x = pd.to_numeric(df[metric], errors="coerce").astype(float)
    good = x.notna() & y.notna()
    unique = int(x[good].nunique())
    corr = float(x[good].rank().corr(y[good].rank())) if unique > 1 else np.nan
    rows.append({
        "metric": metric, "non_missing": int(good.sum()), "unique": unique,
        "min": float(x[good].min()) if good.any() else None,
        "p01": float(x[good].quantile(.01)) if good.any() else None,
        "p10": float(x[good].quantile(.10)) if good.any() else None,
        "median": float(x[good].median()) if good.any() else None,
        "p90": float(x[good].quantile(.90)) if good.any() else None,
        "p99": float(x[good].quantile(.99)) if good.any() else None,
        "max": float(x[good].max()) if good.any() else None,
        "spearman_points": corr,
    })
print("\nMETRICS")
print(pd.DataFrame(rows).to_string(index=False))

print("\nMONTH_BASELINE")
print(df.assign(points=y).groupby("month").agg(
    positions=("points", "size"), net_points=("points", "sum"), avg_points=("points", "mean"),
    win_rate=("points", lambda s: (s > 0).mean()), files=("source_file", "nunique")
).to_string())

print("\nSIDE_BASELINE")
print(df.assign(points=y).groupby(df.side.fillna("<missing>")).agg(
    positions=("points", "size"), net_points=("points", "sum"), avg_points=("points", "mean"),
    win_rate=("points", lambda s: (s > 0).mean()), files=("source_file", "nunique")
).to_string())
