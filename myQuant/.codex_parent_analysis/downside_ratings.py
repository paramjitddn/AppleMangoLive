from pathlib import Path
import json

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
    "large_adverse",
    "term_signed_points_used",
    "entry_decision_id",
    "entry_atr_slope_num",
    "seconds_since_last_entry",
    "atr",
    "atr_delta_last5",
    "ema_fast_slope_points",
    "momentum_quality",
    "adverse_recent_velocity",
    "adverse_points_session_high",
    "adverse_per_minute_last10",
]

ENTRY_COLS = [
    "entry_decision_id",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "green_ticks",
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


def between(metric, low, high):
    x = pd.to_numeric(df[metric], errors="coerce")
    return x.ge(low) & x.lt(high)


PARENTS = {
    "P1 Recent velocity": between("adverse_recent_velocity", -24.0, -22.0),
    "P2 Fast EMA slope": between("ema_fast_slope_points", 0.24, 0.28),
    "P3 Entry spacing": between("seconds_since_last_entry", 65.0, 73.0),
    "P4 EMA gap acceleration": between("ema_gap_delta_last5", 0.45, 0.47),
    "P5 ATR level": between("atr", 0.374, 0.380),
    "P6 Session adverse high": between("adverse_points_session_high", 1.5, 2.4),
    "P7 ATR contraction": between("atr_delta_last5", -0.007, -0.004),
    "P8 Adverse per minute": between("adverse_per_minute_last10", -20.75, -20.0),
    "P9 Morning clock": between("entry_time_seconds", 36540.0, 36720.0),
    "P10 Momentum quality": between("momentum_quality", 90.0, 101.0),
}

CHILDREN = {
    "C1 P1 + momentum [20,30)": PARENTS["P1 Recent velocity"] & between("momentum_delta_last3", 20.0, 30.0),
    "C2 P7 + ATR slope [-.010,-.001)": PARENTS["P7 ATR contraction"] & between("entry_atr_slope_num", -0.010, -0.001),
    "C3 P4 + green ticks = 6": PARENTS["P4 EMA gap acceleration"] & between("green_ticks", 6.0, 7.0),
}


def wilson_upper(count, n, z=1.959963984540054):
    if n == 0:
        return np.nan
    p = count / n
    denom = 1 + z * z / n
    center = p + z * z / (2 * n)
    radius = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return float((center + radius) / denom * 100)


def summarize(mask):
    d = df.loc[mask].copy()
    n = len(d)
    terminal = d.terminal_class.fillna("").astype(str).str.upper()
    bsl = terminal.eq("BSL")
    point_loss5 = d.points.le(-5.0)
    large = terminal.isin(["BSL", "CTS1-H", "CTS2-H"]) | point_loss5
    hard = terminal.isin(["BSL", "CTS1-H"])
    losses = d.loc[d.points.lt(0), "points"]
    month = {}
    for key, g in d.groupby("month"):
        gt = g.terminal_class.fillna("").astype(str).str.upper()
        glarge = gt.isin(["BSL", "CTS1-H", "CTS2-H"]) | g.points.le(-5.0)
        month[str(int(key))] = {
            "n": int(len(g)),
            "bsl_pct": float(gt.eq("BSL").mean() * 100),
            "large_pct": float(glarge.mean() * 100),
        }
    side = {}
    for key, g in d.groupby(d.side.fillna("MISSING")):
        gt = g.terminal_class.fillna("").astype(str).str.upper()
        glarge = gt.isin(["BSL", "CTS1-H", "CTS2-H"]) | g.points.le(-5.0)
        side[str(key)] = {
            "n": int(len(g)),
            "bsl_pct": float(gt.eq("BSL").mean() * 100),
            "large_pct": float(glarge.mean() * 100),
        }
    return {
        "n": int(n),
        "bsl_n": int(bsl.sum()),
        "bsl_pct": float(bsl.mean() * 100),
        "bsl_upper95_pct": wilson_upper(int(bsl.sum()), n),
        "large_adverse_n": int(large.sum()),
        "large_adverse_pct": float(large.mean() * 100),
        "loss_le_5_n": int(point_loss5.sum()),
        "loss_le_5_pct": float(point_loss5.mean() * 100),
        "loss_le_7_5_n": int(d.points.le(-7.5).sum()),
        "loss_le_7_5_pct": float(d.points.le(-7.5).mean() * 100),
        "loss_le_10_n": int(d.points.le(-10.0).sum()),
        "loss_le_10_pct": float(d.points.le(-10.0).mean() * 100),
        "hard_adverse_pct": float(hard.mean() * 100),
        "worst_points": float(d.points.min()),
        "average_losing_trade": float(losses.mean()),
        "month": month,
        "side": side,
    }


baseline = summarize(pd.Series(True, index=df.index))
parents = {name: summarize(mask) for name, mask in PARENTS.items()}
children = {name: summarize(mask) for name, mask in CHILDREN.items()}

for group in (parents, children):
    for stats in group.values():
        stats["bsl_ratio_to_base"] = stats["bsl_pct"] / baseline["bsl_pct"] if baseline["bsl_pct"] else np.nan
        stats["large_ratio_to_base"] = stats["large_adverse_pct"] / baseline["large_adverse_pct"] if baseline["large_adverse_pct"] else np.nan
        stats["downside_ratio"] = float(np.nanmean([stats["bsl_ratio_to_base"], stats["large_ratio_to_base"]]))

ordered = sorted(parents.items(), key=lambda item: (item[1]["downside_ratio"], item[1]["worst_points"] * -1))
for rank, (name, stats) in enumerate(ordered, start=1):
    stats["risk_rank"] = rank

out = {"definition": "BSL/CTS1-H/CTS2-H terminal class OR term_signed_points_used <= -5", "baseline": baseline, "parents": parents, "children": children}
Path(".codex_parent_analysis/downside_ratings.json").write_text(
    json.dumps(out, indent=2, allow_nan=True), encoding="utf-8"
)

rows = []
for name, stats in ordered:
    rows.append({
        "rank": stats["risk_rank"],
        "option": name,
        "n": stats["n"],
        "bsl": f"{stats['bsl_n']} ({stats['bsl_pct']:.2f}%)",
        "large": f"{stats['large_adverse_n']} ({stats['large_adverse_pct']:.2f}%)",
        "le5": f"{stats['loss_le_5_n']} ({stats['loss_le_5_pct']:.2f}%)",
        "le7.5": f"{stats['loss_le_7_5_n']} ({stats['loss_le_7_5_pct']:.2f}%)",
        "le10": f"{stats['loss_le_10_n']} ({stats['loss_le_10_pct']:.2f}%)",
        "worst": stats["worst_points"],
        "risk_ratio": round(stats["downside_ratio"], 3),
    })

print("BASELINE")
print(json.dumps(baseline, indent=2, allow_nan=True))
print("\nPARENTS")
print(pd.DataFrame(rows).to_string(index=False))
print("\nCHILDREN")
print(json.dumps(children, indent=2, allow_nan=True))
