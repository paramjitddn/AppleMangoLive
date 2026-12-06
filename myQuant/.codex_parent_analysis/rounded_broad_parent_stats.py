from broad_parent_childability import load, mask_between, stats


d = load()
candidates = {
    "Adverse per minute [-22,-19)": ("adverse_per_minute_last10", -22.0, -19.0),
    "ATR slope negative [-.0175,-.015)": ("entry_atr_slope_num", -0.0175, -0.015),
    "ATR slope positive [.058,.09)": ("entry_atr_slope_num", 0.058, 0.09),
    "Signed EMA gap [.40,.50)": ("entry_ema_gap_signed_num", 0.40, 0.50),
    "Recent velocity [-24,-21)": ("adverse_recent_velocity", -24.0, -21.0),
    "Session high [64.5,70.25)": ("adverse_points_session_high", 64.5, 70.25),
    "Session high [1.5,4)": ("adverse_points_session_high", 1.5, 4.0),
    "Recent high [10,13.25)": ("adverse_points_recent_high", 10.0, 13.25),
    "Entry spacing [65,75)": ("seconds_since_last_entry", 65.0, 75.0),
    "Morning [10:09,10:22)": ("entry_time_seconds", 10 * 3600 + 9 * 60, 10 * 3600 + 22 * 60),
    "EMA gap delta5 [.42,.50)": ("ema_gap_delta_last5", 0.42, 0.50),
    "ATR delta5 [-.012,0)": ("atr_delta_last5", -0.012, 0.0),
}

rows = []
for name, (metric, low, high) in candidates.items():
    rows.append({"name": name, "metric": metric, "low": low, "high": high, **stats(d, mask_between(d, metric, low, high))})

import pandas as pd

out = pd.DataFrame(rows)
out.to_json(".codex_parent_analysis/rounded_broad_parent_stats.json", orient="records", indent=2)
print(out.to_string(index=False))
