import json
from pathlib import Path

import numpy as np
import pandas as pd


data = json.loads(
    Path(".codex_parent_analysis/broad_parent_expansion.json").read_text(encoding="utf-8")
)

for name, family in data["families"].items():
    rows = [row for row in family["all"] if row["n"] >= 300]
    rows.sort(key=lambda row: (row["avg"], row["n"]), reverse=True)
    table = []
    for row in rows[:20]:
        table.append(
            {
                "range": f"[{row['low']},{row['high']})",
                "n": row["n"],
                "net": round(row["net"], 1),
                "avg": round(row["avg"], 3),
                "pf": round(row["pf"], 3),
                "bsl": round(row["bsl_pct"], 2),
                "large": round(row["large_pct"], 2),
                "loss5": round(row["loss5_pct"], 2),
                "months": "/".join(f"{v['net']:.1f}" for v in row["month"].values()),
                "sides": "/".join(f"{v['net']:.1f}" for v in row["side"].values()),
            }
        )
    print(f"\n{name} TOP EXPECTANCY")
    print(pd.DataFrame(table).to_string(index=False))


SELECTED = {
    "P1 Recent velocity": [(-24.0, -18.0), (-30.0, -18.0), (-32.0, -18.0)],
    "P2 Fast EMA slope": [(0.24, 0.30), (0.20, 0.30)],
    "P3 Entry spacing": [(64.0, 75.0), (65.0, 78.0), (45.0, 80.0)],
    "P4 EMA gap acceleration": [(0.45, 0.55), (0.45, 0.70), (0.44, 0.70)],
    "P5 ATR level": [(0.374, 0.400), (0.374, 0.420)],
    "P6 Session adverse high": [(1.5, 4.0), (0.5, 4.0)],
    "P7 ATR contraction": [(-0.008, 0.005), (-0.010, 0.005)],
    "P8 Adverse per minute": [(-21.0, -18.0), (-22.5, -17.5)],
}

print("\n\nSELECTED VARIANTS")
selected_table = []
for name, pairs in SELECTED.items():
    family = data["families"][name]
    for low, high in pairs:
        row = next(
            r
            for r in family["all"]
            if np.isclose(r["low"], low) and np.isclose(r["high"], high)
        )
        selected_table.append(
            {
                "family": name,
                "range": f"[{low},{high})",
                "n": row["n"],
                "net": round(row["net"], 2),
                "avg": round(row["avg"], 4),
                "pf": round(row["pf"], 3),
                "bsl": round(row["bsl_pct"], 2),
                "large": round(row["large_pct"], 2),
                "loss5": round(row["loss5_pct"], 2),
                "months": "/".join(f"{v['net']:.1f}" for v in row["month"].values()),
                "sides": "/".join(f"{v['net']:.1f}" for v in row["side"].values()),
            }
        )
print(pd.DataFrame(selected_table).to_string(index=False))
