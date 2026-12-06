from pathlib import Path

import numpy as np
import pandas as pd


RAW = Path(
    r"C:\Users\user\Desktop\BotResults\results\Forward Test\data\Analysis\noRulesBase"
    r"\forward_test_raw_20260719_221746.xlsx"
)

POSITION_COLUMNS = [
    "source_file",
    "entry_time",
    "side",
    "terminal_class",
    "term_signed_points_used",
    "entry_decision_id",
    "entry_atr_slope_num",
    "atr_delta_last5",
    "adverse_recent_velocity",
]
ENTRY_COLUMNS = [
    "entry_decision_id",
    "ema_gap_delta_last5",
    "momentum_delta_last3",
    "green_ticks",
]


positions = pd.read_excel(RAW, sheet_name="AllPositions", usecols=POSITION_COLUMNS)
entries = pd.read_excel(RAW, sheet_name="EntryAnalysis", usecols=ENTRY_COLUMNS)
data = positions.merge(entries, on="entry_decision_id", how="left", validate="one_to_one")
data["points"] = pd.to_numeric(data["term_signed_points_used"], errors="coerce")
data["terminal"] = data["terminal_class"].fillna("").astype(str).str.upper().str.strip()


def band(metric, low, high):
    values = pd.to_numeric(data[metric], errors="coerce")
    return values.ge(low) & values.lt(high)


masks = {
    "Baseline": data["points"].notna(),
    "P1 ARV parent": band("adverse_recent_velocity", -24, -22),
    "P1 child MOM20": band("adverse_recent_velocity", -24, -22)
    & band("momentum_delta_last3", 20, 30),
    "P7 ATR-d5 parent": band("atr_delta_last5", -0.007, -0.004),
    "P7 child entry-ATR-slope": band("atr_delta_last5", -0.007, -0.004)
    & band("entry_atr_slope_num", -0.010, -0.001),
    "P4 EMA-gap-d5 parent": band("ema_gap_delta_last5", 0.45, 0.47),
    "P4 child green_ticks=6": band("ema_gap_delta_last5", 0.45, 0.47)
    & band("green_ticks", 6, 7),
}


def summarize(name, mask):
    frame = data.loc[mask & data["points"].notna()].copy()
    points = frame["points"]
    bsl = frame["terminal"].eq("BSL")
    cts1h = frame["terminal"].eq("CTS1-H")
    cts2h = frame["terminal"].eq("CTS2-H")
    # This is the source analysis script's canonical definition.
    large_adverse = bsl | cts1h | cts2h | points.le(-5)
    losses = points.lt(0)

    def wilson(successes, trials, z=1.959963984540054):
        if not trials:
            return (np.nan, np.nan)
        proportion = successes / trials
        denominator = 1 + z**2 / trials
        center = (proportion + z**2 / (2 * trials)) / denominator
        radius = (
            z
            * np.sqrt(proportion * (1 - proportion) / trials + z**2 / (4 * trials**2))
            / denominator
        )
        return 100 * (center - radius), 100 * (center + radius)

    bsl_low, bsl_high = wilson(int(bsl.sum()), len(frame))
    large_low, large_high = wilson(int(large_adverse.sum()), len(frame))
    row = {
        "candidate": name,
        "n": len(frame),
        "bsl_n": int(bsl.sum()),
        "bsl_pct": 100 * bsl.mean(),
        "bsl_ci95_low": bsl_low,
        "bsl_ci95_high": bsl_high,
        "large_adverse_n": int(large_adverse.sum()),
        "large_adverse_pct": 100 * large_adverse.mean(),
        "large_ci95_low": large_low,
        "large_ci95_high": large_high,
        "hard_adverse_n": int((bsl | cts1h).sum()),
        "hard_adverse_pct": 100 * (bsl | cts1h).mean(),
        "le_5_n": int(points.le(-5).sum()),
        "le_5_pct": 100 * points.le(-5).mean(),
        "le_7_5_n": int(points.le(-7.5).sum()),
        "le_7_5_pct": 100 * points.le(-7.5).mean(),
        "le_10_n": int(points.le(-10).sum()),
        "le_10_pct": 100 * points.le(-10).mean(),
        "loss_n": int(losses.sum()),
        "loss_pct": 100 * losses.mean(),
        "avg_loser": points[losses].mean(),
        "worst_points": points.min(),
        "negative_points": points[losses].sum(),
        "avg_points": points.mean(),
        "net_points": points.sum(),
    }
    return row


summary = pd.DataFrame([summarize(name, mask) for name, mask in masks.items()])
pd.set_option("display.max_columns", None)
pd.set_option("display.width", 240)
print(summary.to_string(index=False, float_format=lambda value: f"{value:.4f}"))

print("\nTerminal counts by candidate")
for name, mask in masks.items():
    frame = data.loc[mask & data["points"].notna()]
    print(f"\n{name} (n={len(frame)})")
    print(frame["terminal"].value_counts().to_string())

print("\nLarge-adverse rows in children")
for name in ["P1 child MOM20", "P7 child entry-ATR-slope", "P4 child green_ticks=6"]:
    frame = data.loc[masks[name] & data["points"].notna()].copy()
    large = (
        frame["terminal"].isin(["BSL", "CTS1-H", "CTS2-H"])
        | frame["points"].le(-5)
    )
    columns = ["source_file", "entry_time", "side", "terminal", "points"]
    print(f"\n{name}")
    print(frame.loc[large, columns].sort_values("points").to_string(index=False))
