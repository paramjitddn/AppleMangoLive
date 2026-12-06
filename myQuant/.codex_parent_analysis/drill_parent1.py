from pathlib import Path
import pandas as pd

path = Path(__file__).resolve().parent / "parent1_analysis" / "positions.csv"
df = pd.read_csv(path)


def stats(frame):
    gp = frame.gross_pnl.sum()
    charges = frame.commission.sum()
    wins = frame.loc[frame.gross_pnl > 0, "gross_pnl"].sum()
    losses = frame.loc[frame.gross_pnl < 0, "gross_pnl"].sum()
    return {
        "N": len(frame),
        "gross": round(gp, 2),
        "charges": round(charges, 2),
        "net": round(frame.net_pnl.sum(), 2),
        "PF": round(wins / abs(losses), 3) if losses else None,
        "LL_n": int(frame.large_loss.sum()),
        "LL_pct": round(100 * frame.large_loss.mean(), 2),
        "BSL_n": int(frame.standalone_bsl.sum()),
        "BSL_pct": round(100 * frame.standalone_bsl.mean(), 2),
    }


candidates = {
    "all": pd.Series(True, index=df.index),
    "green_[6,9)": df.d_green_ticks.between(6, 9, inclusive="left"),
    "green_6": df.d_green_ticks.eq(6),
    "green_>=6": df.d_green_ticks.ge(6),
    "ema_[.30,.45)": df.d_entry_ema_gap_signed.between(.30, .45, inclusive="left"),
    "ema_[.30,.525)": df.d_entry_ema_gap_signed.between(.30, .525, inclusive="left"),
    "ema_[.32,.525)": df.d_entry_ema_gap_signed.between(.32, .525, inclusive="left"),
    "momentum_>=20": df.d_momentum_delta_last3.ge(20),
    "atr_[.5,1)": df.d_entry_atr.between(.5, 1.0, inclusive="left"),
    "avoid_session_[10,20)": ~df.d_adverse_points_session_high.between(10, 20, inclusive="left"),
}

for name, mask in candidates.items():
    sub = df[mask.fillna(False)]
    print("\n", name, stats(sub))
    print("month", {month: stats(g) for month, g in sub.groupby("month")})
    print("side", {side: stats(g) for side, g in sub.groupby("side")})

green = df[df.d_green_ticks.between(6, 9, inclusive="left")]
print("\nGREEN [6,9) EXIT PATHS")
print(pd.DataFrame([{"path": key, **stats(group)} for key, group in green.groupby("exit_path")]).sort_values("gross").to_string(index=False).replace("→", "->"))

print("\nGREEN [6,9) METRIC SLICES")
specs = {
    "ema": ("d_entry_ema_gap_signed", [.15, .225, .30, .375, .45, .525]),
    "recent": ("d_adverse_points_recent_high", [3, 5, 7, 9, 11, 13]),
    "atr": ("d_entry_atr", [0, .3, .5, .7, 1, 2]),
    "momentum": ("d_momentum_delta_last3", [-100, -20, 0, 20, 40, 200]),
    "atr_slope": ("d_entry_atr_slope", [-1, -.03, 0, .03, 1]),
    "session_high": ("d_adverse_points_session_high", [3, 10, 20, 40, 80, 1000]),
}
rows = []
for label, (metric, bins) in specs.items():
    cut = pd.cut(green[metric], bins=bins, right=False)
    for interval, group in green.groupby(cut, observed=True):
        rows.append({"metric": label, "slice": str(interval), **stats(group)})
print(pd.DataFrame(rows).to_string(index=False))
